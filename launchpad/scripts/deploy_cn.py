"""Create a named CN environment and finish its policy-engine installation.

Run with the backend uv environment. Configuration contains SSM parameter NAMES,
never passwords. plan is read-only; apply creates only a new tagged stack or
resumes a stack recorded in this run's state file. It never updates another stack.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import re
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import boto3
import httpx
from botocore.exceptions import ClientError

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from scripts.env_guard import require_env_name, require_stack_name  # noqa: E402

from scripts import deploy_cn_host_state as host_state  # noqa: E402


def host_template_parameters() -> set[str]:
    """The parameter names of the host template (the keys under its top-level
    `Parameters:`), read from the file this release ships."""
    names: set[str] = set()
    inside = False
    template = REPO / "infra/ec2/launchpad-cn-ec2.yaml"
    for line in template.read_text(encoding="utf-8").splitlines():
        if re.fullmatch(r"[A-Za-z]+:\s*", line):
            inside = line.startswith("Parameters:")
        elif inside and (found := re.fullmatch(r"  ([A-Za-z0-9]+):\s*", line)):
            names.add(found.group(1))
    return names


#: Where the host is placed: the host template's four network parameters, each required.
#: The host stack creates no network — the VPC is the environment's own (platform/network)
#: or one the operator already has, and whoever writes this config names it by id.
NETWORK_PARAMETERS = {
    "VpcId": (r"vpc-[0-9a-f]{8,17}", "the VPC the environment lives in (vpc-…)"),
    "PublicSubnetId": (
        r"subnet-[0-9a-f]{8,17}",
        "the public subnet of that VPC the host and the console's load balancer are "
        "placed in (subnet-…)",
    ),
    "PrivateSubnetIds": (
        r"subnet-[0-9a-f]{8,17},subnet-[0-9a-f]{8,17}",
        "the two private subnets of that VPC the policy interceptor runs in, in two "
        "availability zones (subnet-…,subnet-…: exactly two, one comma, no spaces)",
    ),
    "S3PrefixListId": (
        r"pl-[0-9a-f]{8,17}",
        "the S3 prefix list of the region (pl-…; `aws ec2 describe-prefix-lists`, the one "
        "named com.amazonaws.<region>.s3)",
    ),
}


def require_network_parameters(params: dict) -> None:
    """The four network parameters are in the config, each of its shape. Nothing here has
    a default and nothing is looked up for the operator: a host in the wrong network is
    found twenty minutes later, or never."""
    for key, (pattern, what) in NETWORK_PARAMETERS.items():
        value = params.get(key)
        if value is None or value == "":
            raise ValueError(
                f"Missing parameters.{key}: {what}. The host stack creates no network; "
                "it is placed in the one this config names"
            )
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise ValueError(f"parameters.{key} must be {what}")
    private = params["PrivateSubnetIds"].split(",")
    if len(set(private)) != 2 or params["PublicSubnetId"] in private:
        raise ValueError(
            "parameters.PrivateSubnetIds must name two different subnets, neither of them "
            "parameters.PublicSubnetId"
        )


def require_host_parameters(params: dict) -> None:
    """What a config must say to create a host from this release's template."""
    # A key the host template does not have: a repository address and its key
    # (GitRepoUrl, GitRef, GitDeployKeyParameter — the code is a bundle in CodeBucket),
    # a model provider's key parameter, or a typo. CloudFormation would refuse it only
    # at stack creation.
    unknown = sorted(set(params) - host_template_parameters())
    if unknown:
        raise ValueError(
            f"{', '.join(unknown)}: not a parameter of the host template "
            "(infra/ec2/launchpad-cn-ec2.yaml) in this release. Remove the key"
        )
    if not params.get("CodeBucket"):
        raise ValueError(
            "Missing parameters.CodeBucket: the bucket the host takes its code bundle from "
            "(the environment's artifact bucket) has no default"
        )
    if not re.fullmatch(r"[0-9a-f]{40}", str(params.get("GitCommit") or "")):
        raise ValueError(
            "parameters.GitCommit must be the full commit id of the release to deploy "
            "(40 lower-case hex digits; `git rev-parse <tag>^{commit}`): there is no default, "
            "and the code bundle in CodeBucket is named after it"
        )
    require_network_parameters(params)


def read_config(path: Path, *, deployed: bool = False) -> dict:
    """The deployment config, checked. `deployed`: the config of an environment that
    exists, read to update its stacks in place (scripts/host_stack_update.py). It is bound
    to its state file and stays as it was written, so what it says about a NEW host — the
    host template's parameters, where its code comes from — is not checked against this
    release: the stack keeps its own values, and a host is never created this way."""
    cfg = json.loads(path.read_text())
    # First: an empty or frozen environment name must stop before anything else is read.
    cfg["environment"] = require_env_name(cfg.get("environment"), source="environment")
    require_stack_name(cfg.get("stack_name"), cfg["environment"], source="stack_name")
    for key in ("account_id", "region", "release_bucket"):
        if not cfg.get(key):
            raise ValueError(f"Missing {key}")
    if not re.fullmatch(r"\d{12}", cfg["account_id"]):
        raise ValueError("account_id must be the destination account's 12 digits")
    if cfg["region"] != "cn-northwest-1":
        raise ValueError("This release is validated for cn-northwest-1 only")
    if cfg.get("console_entry", "direct") not in ("direct", "public_nlb"):
        raise ValueError("console_entry must be direct or public_nlb")
    params = cfg["parameters"]
    for key in ("AuthPasswordPolicy", "AuthPasswordMinLength"):
        if key in params:
            raise ValueError(
                f"{key} is not a parameter: the console has no local passwords "
                "besides the built-in administrator's (unified sign-in). Remove the key"
            )
    validate_unified_sign_in(params)
    validate_data_pages(params, cfg.get("console_address"))
    # Where the identity provider's own calls come from (its network's NAT address): the
    # console's entry must admit it, or a session ended there is never reported here.
    try:
        provider = ipaddress.ip_network(params.get("IdentityProviderCidr", ""), strict=False)
    except ValueError:
        provider = None
    if provider is None or provider.version != 4 or provider.prefixlen == 0:
        raise ValueError(
            "parameters.IdentityProviderCidr must be the identity provider's egress address "
            "as a specific IPv4 CIDR (the NAT gateway of its network, /32)"
        )
    if "MemoryDomainMode" in params:
        raise ValueError(
            "MemoryDomainMode is not a parameter: every environment owns its "
            "own OpenSearch domain. Remove the key"
        )
    if not deployed:
        require_host_parameters(params)
    for key in HOST_ADDRESS_PARAMETERS:
        if key in params:
            raise ValueError(
                f"parameters.{key} is not a config value: the host's own address is "
                "host_address {allocation_id, ip_address}, from the addresses stack"
            )
    network = ipaddress.ip_network(params["AllowedCidr"], strict=False)
    if network.version != 4 or network.prefixlen == 0:
        raise ValueError("AllowedCidr must be a specific IPv4 CIDR")
    if params.get("TlsMode", "selfsigned") != "selfsigned":
        raise ValueError("The distribution deployment requires HTTPS")
    port = str(params.get("ConsolePort", "8443"))
    if not port.isdigit() or not 1024 <= int(port) <= 65535:
        raise ValueError("ConsolePort must be an integer between 1024 and 65535")
    if cfg.get("console_entry") == "public_nlb" and int(port) == 8080:
        raise ValueError("public_nlb requires a port other than 8080")
    validate_console_address(cfg)
    validate_host_address(cfg)
    validate_console_access(cfg)
    # the data volume and the image: what the host must not lose
    host_state.validate_config(cfg)
    for key in host_state.HOST_PARAMETERS.values():
        if key in params:
            raise ValueError(
                f"parameters.{key} is not a config value: it is an output of the host state "
                f"stack ({host_state.state_stack_name(cfg)}), which this script creates and reads"
            )
    if not re.fullmatch(r"[\w.-]+", params.get("ConsolePasswordParameter", "")):
        raise ValueError("ConsolePasswordParameter must name a flat SSM parameter")
    validate_model_key_parameter(params)
    cfg["engine_artifact"] = str((path.parent / cfg["engine_artifact"]).resolve())
    return cfg


def validate_model_key_parameter(params: dict) -> None:
    """`ModelKeyParameter` is optional: the name of a SecureString the operator already
    has, holding the model gateway's key (the gateway belongs to no environment, so its key
    need not be copied into a parameter of each one). The host role is given the read of
    `parameter/<name>`, so the name is a flat one, like the password's — and not the
    password's own."""
    name = params.get("ModelKeyParameter", "")
    if not name:
        return
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name):
        raise ValueError(
            "ModelKeyParameter must name a flat SSM parameter (letters, digits, '.', '_' "
            "and '-', at most 128, no slashes: only the name, never an ARN or the key)"
        )
    if name == params.get("ConsolePasswordParameter"):
        raise ValueError(
            "ModelKeyParameter names the same parameter as ConsolePasswordParameter: the "
            "built-in administrator's password is not a model key"
        )


def require_model_key_parameter(ssm, cfg: dict) -> None:
    """Read-only, before anything is created: the parameter the config names for the
    model gateway's key exists in this region, is a SecureString and is encrypted with the
    account's default key — the host role is given `ssm:GetParameter` on it and no
    `kms:Decrypt`. Only the metadata is read (DescribeParameters), never the value."""
    name = cfg["parameters"].get("ModelKeyParameter", "")
    if not name:
        return
    rows = ssm.describe_parameters(
        ParameterFilters=[{"Key": "Name", "Option": "Equals", "Values": [name]}]
    )["Parameters"]
    found = next((row for row in rows if row.get("Name") == name), None)
    if found is None:
        raise RuntimeError(
            f"ModelKeyParameter {name} does not exist in {cfg['region']} (or this identity "
            "may not see it): name a SecureString that holds the model gateway's key, or "
            "remove the key from the config"
        )
    if found.get("Type") != "SecureString":
        raise RuntimeError(
            f"ModelKeyParameter {name} is a {found.get('Type')}, not a SecureString"
        )
    if found.get("KeyId") != "alias/aws/ssm":
        raise RuntimeError(
            f"ModelKeyParameter {name} is encrypted with {found.get('KeyId')}, not the "
            "account's default key alias/aws/ssm: the host role is given the read of the "
            "parameter and no kms:Decrypt, so the console could not read it. Store the key "
            "under the default key, or remove ModelKeyParameter from the config"
        )


# What the identity stack publishes for this console; the host template takes the four
# names (infra/ec2/launchpad-cn-ec2.yaml, same patterns) and the instance role may read
# exactly the first three and invoke exactly the fourth. Contract:
# docs/cn/interfaces/users-and-ownership.md §9.
UNIFIED_SIGN_IN_PARAMETERS = {
    "ConsoleTlsSecretName": (
        r"[A-Za-z0-9][A-Za-z0-9_+=.@-]*-entry/launchpad-tls",
        "the console certificate issued by the entry CA, <prefix>-<env>-entry/launchpad-tls",
    ),
    "UnifiedSignInSecretName": (
        r"[A-Za-z0-9][A-Za-z0-9_+=.@-]*-idp/login/launchpad-web",
        "the login client's credentials, <prefix>-<env>-idp/login/launchpad-web",
    ),
    "EntryCaCertificateParameter": (
        r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/entry/ca-certificate",
        "the entry's CA certificate, /<ssm prefix>/<env>/entry/ca-certificate",
    ),
    # Without it a person disabled at the identity provider keeps their console account
    # and `/v1` access credentials: the backend asks this function who may still sign in.
    "IdentityDirectoryFunctionName": (
        r"[A-Za-z0-9][A-Za-z0-9_-]*-idp-directory",
        "the identity stack's read-only function, <prefix>-<env>-idp-directory",
    ),
}


def validate_unified_sign_in(params: dict) -> None:
    """Every environment signs users in at the shared identity provider: all four names
    are required, there is no deployment without them."""
    for key, (pattern, what) in UNIFIED_SIGN_IN_PARAMETERS.items():
        value = params.get(key)
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise ValueError(
                f"parameters.{key} must name {what} (a name from the identity stack, "
                "not an ARN)"
            )


# The console's data pages (COA's pages inside the console): nginx on the host forwards
# their API calls to COA's entry and nothing else, so the origin must be exactly that —
# scheme, host, port. Same pattern as the host template's CoaEntryOrigin and as
# infra/ec2/nginx-site.sh, which renders it into the site.
COA_ENTRY_ORIGIN = r"https://[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?"
DATA_PAGES_CLIENT_ID = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"


def validate_data_pages(params: dict, console_address: object) -> None:
    """Every environment has COA next to it: the entry's origin is required. Without it
    the console's data pages have no runtime configuration and nothing to call."""
    origin = params.get("CoaEntryOrigin")
    if not isinstance(origin, str) or not re.fullmatch(COA_ENTRY_ORIGIN, origin):
        raise ValueError(
            "parameters.CoaEntryOrigin must be the origin of COA's entry, "
            "https://<entry address>:<port>, without a path"
        )
    host = urlsplit(origin).hostname
    if isinstance(console_address, dict) and host == console_address.get("ip_address"):
        raise ValueError(
            "parameters.CoaEntryOrigin is the console's own address: it must be COA's entry "
            "(the console would forward the data pages' calls to itself)"
        )
    client = params.get("DataPagesClientId", "coa-mcp-cli")
    if not isinstance(client, str) or not re.fullmatch(DATA_PAGES_CLIENT_ID, client):
        raise ValueError("parameters.DataPagesClientId must be a client id (default coa-mcp-cli)")


def require_sign_in_sources(session, ssm, cfg: dict) -> None:
    """Read-only, before anything is created: the two secrets and the CA parameter exist.
    Only metadata is read — never a secret's value. A host booted against a name that does
    not exist fails twenty minutes later, at its first-boot signal."""
    params = cfg["parameters"]
    secrets = session.client("secretsmanager")
    for key in ("ConsoleTlsSecretName", "UnifiedSignInSecretName"):
        try:
            secrets.describe_secret(SecretId=params[key])
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            raise ValueError(
                f"parameters.{key} cannot be found ({code}): deploy the identity stack "
                "with this console's origin first"
            ) from None
    name = params["EntryCaCertificateParameter"]
    try:
        parameter = ssm.get_parameter(Name=name, WithDecryption=False)["Parameter"]
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        raise ValueError(
            f"parameters.EntryCaCertificateParameter cannot be read ({code})"
        ) from None
    if parameter["Type"] != "String":
        raise ValueError("EntryCaCertificateParameter must be the public certificate (String)")


def validate_console_address(cfg: dict) -> None:
    """The NLB allocates no address: public_nlb names the one the addresses stack allocated."""
    address = cfg.get("console_address")
    if cfg.get("console_entry", "direct") != "public_nlb":
        if address is not None:
            raise ValueError("console_address requires console_entry=public_nlb")
        return
    if not isinstance(address, dict) or set(address) != {"allocation_id", "ip_address"}:
        raise ValueError(
            "public_nlb requires console_address {allocation_id, ip_address}: the console "
            "address of the addresses stack (platform/addresses); the NLB stack allocates none"
        )
    if not re.fullmatch(r"eipalloc-[0-9a-f]{8,17}", str(address["allocation_id"])):
        raise ValueError("console_address.allocation_id must be an Elastic IP allocation id")
    try:
        parsed = ipaddress.IPv4Address(address["ip_address"])
    except (ipaddress.AddressValueError, TypeError) as exc:
        raise ValueError("console_address.ip_address must be an IPv4 address") from exc
    if str(parsed) != address["ip_address"]:
        raise ValueError("console_address.ip_address must be an IPv4 address")


#: the host template's two parameters for the host's own address ← the config's host_address
HOST_ADDRESS_PARAMETERS = {"HostEipAllocationId": "allocation_id", "HostIpAddress": "ip_address"}


def validate_host_address(cfg: dict) -> None:
    """The host's own address: an Elastic IP of the addresses stack, handed in.

    COA's entry is told this address before the host exists (it may hold half of every
    per-address allowance there, and the console's tokens are accepted from it alone), so
    the host stack associates the one it is given and allocates none. The key is absent
    only in the config of an environment whose host stack owns its address: that config
    must keep loading unchanged (its state file is tied to it), and `require_host_address`
    refuses to CREATE a host stack without the key.
    """
    address = cfg.get("host_address")
    if address is None:
        return
    if not isinstance(address, dict) or set(address) != {"allocation_id", "ip_address"}:
        raise ValueError(
            "host_address must be {allocation_id, ip_address}: the addresses stack's "
            "HostAllocationId and HostIpAddress outputs (platform/addresses)"
        )
    if not re.fullmatch(r"eipalloc-[0-9a-f]{8,17}", str(address["allocation_id"])):
        raise ValueError("host_address.allocation_id must be an Elastic IP allocation id")
    try:
        parsed = ipaddress.ip_address(address["ip_address"])
    except ValueError as exc:
        raise ValueError("host_address.ip_address must be an IPv4 address") from exc
    if parsed.version != 4:
        raise ValueError("host_address.ip_address must be an IPv4 address")
    console = cfg.get("console_address")
    if isinstance(console, dict) and (
        address["allocation_id"] == console.get("allocation_id")
        or address["ip_address"] == console.get("ip_address")
    ):
        raise ValueError(
            "host_address is the console's address: the host has its own (the addresses "
            "stack's HostAllocationId / HostIpAddress, not ConsoleAllocationId / ConsoleIpAddress)"
        )
    if urlsplit(cfg["parameters"]["CoaEntryOrigin"]).hostname == address["ip_address"]:
        raise ValueError(
            "host_address is the address of COA's entry (parameters.CoaEntryOrigin): the host "
            "has its own"
        )


def host_address_parameters(cfg: dict) -> dict[str, str]:
    """The host template's address parameters; none for the config of a host stack that
    owns its address."""
    address = cfg.get("host_address")
    if not address:
        return {}
    return {key: address[field] for key, field in HOST_ADDRESS_PARAMETERS.items()}


CIDR = r"(\d{1,3}\.){3}\d{1,3}/([1-9]|[12]\d|3[0-2])"


def validate_console_access(cfg: dict) -> None:
    """Who may reach the NLB's listener: everyone (the default, the sign-in is the gate)
    or one to four CIDR blocks — the NLB template's AccessMode / AllowedCidrs."""
    access = cfg.get("console_access")
    if access is None:
        return
    if cfg.get("console_entry", "direct") != "public_nlb":
        raise ValueError("console_access requires console_entry=public_nlb")
    if not isinstance(access, dict) or set(access) - {"mode", "allowed_cidrs"}:
        raise ValueError("console_access takes mode and allowed_cidrs")
    mode, cidrs = access.get("mode"), access.get("allowed_cidrs", [])
    if mode == "OpenToInternet" and not cidrs:
        return
    valid = (
        mode == "AllowedCidrs" and isinstance(cidrs, list) and 1 <= len(cidrs) <= 4
        and all(isinstance(c, str) and re.fullmatch(CIDR, c) for c in cidrs)
    )
    if not valid:
        raise ValueError(
            "console_access is {mode: OpenToInternet} or {mode: AllowedCidrs, allowed_cidrs: "
            "[one to four IPv4 CIDR blocks, none of them /0]}"
        )


def nlb_access(cfg: dict, state: dict) -> dict:
    """The NLB stack's access parameters: what scripts/host_stack_update.py last applied
    (recorded in the state file), else the config's console_access, else open."""
    recorded = state.get("nlb_access")
    if recorded:
        return dict(recorded)
    access = cfg.get("console_access") or {"mode": "OpenToInternet"}
    if access["mode"] == "AllowedCidrs":
        return {"AccessMode": "AllowedCidrs", "AllowedCidrs": ",".join(access["allowed_cidrs"])}
    return {"AccessMode": "OpenToInternet"}


def require_console_address(ec2, cfg: dict, nlb: dict | None) -> dict:
    """Read-only: the configured address exists, is the one named, and is free for the NLB.

    CloudFormation cannot tie an allocation id to its address, and both are advertised
    (redirect URI, certificate), so a mismatch must stop before any stack is created.
    """
    wanted = cfg["console_address"]
    try:
        rows = ec2.describe_addresses(AllocationIds=[wanted["allocation_id"]])["Addresses"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in (
            "InvalidAllocationID.NotFound", "InvalidAddressID.NotFound",
        ):
            raise
        rows = []
    if len(rows) != 1:
        raise RuntimeError(
            "console_address.allocation_id is not an Elastic IP of this account and region; "
            "deploy the addresses stack (platform/addresses) first"
        )
    if rows[0].get("PublicIp") != wanted["ip_address"]:
        raise RuntimeError(
            "console_address.allocation_id and ip_address do not belong together; copy both "
            "from the addresses stack's outputs"
        )
    if rows[0].get("AssociationId") and nlb is None:
        raise RuntimeError(
            "The console address is already associated with another resource; the NLB stack "
            "of this environment does not exist yet, so it cannot be this environment's"
        )
    return {**wanted, "associated": bool(rows[0].get("AssociationId"))}


def require_host_address(ec2, cfg: dict, stack: dict | None) -> dict | None:
    """Read-only: the host's address exists, is the one named, and is free for this host.

    ``None`` for a host stack that owns its address — one that exists and whose
    config names no address. A host stack that is still to be
    created always needs the address: the stack allocates none.
    """
    wanted = cfg.get("host_address")
    if wanted is None:
        if stack is None:
            raise RuntimeError(
                "The config has no host_address: a new host takes its own address from the "
                "addresses stack (outputs HostAllocationId and HostIpAddress; for a stack "
                "created before it held one, platform/addresses/addresses.py add-host-address). "
                "COA's entry must have been deployed with that address "
                "(SCL_LAUNCHPAD_HOST_ADDRESS) — it accepts the console's tokens from it alone"
            )
        return None
    try:
        rows = ec2.describe_addresses(AllocationIds=[wanted["allocation_id"]])["Addresses"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in (
            "InvalidAllocationID.NotFound", "InvalidAddressID.NotFound",
        ):
            raise
        rows = []
    if len(rows) != 1:
        raise RuntimeError(
            "host_address.allocation_id is not an Elastic IP of this account and region; "
            "deploy the addresses stack (platform/addresses) first"
        )
    if rows[0].get("PublicIp") != wanted["ip_address"]:
        raise RuntimeError(
            "host_address.allocation_id and ip_address do not belong together; copy both "
            "from the addresses stack's outputs"
        )
    instance = next(
        (o["OutputValue"] for o in (stack or {}).get("Outputs") or []
         if o["OutputKey"] == "InstanceId"), None,
    )
    if rows[0].get("AssociationId") and rows[0].get("InstanceId") != instance:
        # No stack yet, a stack still being created (no outputs), or another instance: an
        # address somebody uses is never taken from them.
        raise RuntimeError(
            "The host address is already associated with another resource, not with this "
            "environment's host; it cannot be given to this host"
        )
    return {**wanted, "associated": bool(rows[0].get("AssociationId"))}


def require_network(ec2, cfg: dict) -> dict:
    """Read-only: the three subnets the config names exist, are subnets of the VPC it
    names, and the interceptor's two are in two availability zones. Returns what was
    found — `zone` is the public subnet's: the host is placed there, so its data volume
    is too (a volume attaches only within its own zone).

    Not asked here: whether the subnets route where they should, how many addresses are
    free, the VPC's DNS settings. That is the check of the network itself
    (platform/network), made before this script runs."""
    params = cfg["parameters"]
    public, private = params["PublicSubnetId"], params["PrivateSubnetIds"].split(",")
    try:
        rows = ec2.describe_subnets(SubnetIds=[public, *private])["Subnets"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "InvalidSubnetID.NotFound":
            raise
        raise RuntimeError(
            "parameters.PublicSubnetId / PrivateSubnetIds name a subnet that does not exist "
            f"in this account and region: {exc.response['Error'].get('Message', '')}"
        ) from None
    found = {row["SubnetId"]: row for row in rows}
    missing = [subnet for subnet in (public, *private) if subnet not in found]
    if missing:
        raise RuntimeError(
            f"parameters name a subnet that does not exist: {', '.join(missing)}"
        )
    elsewhere = [subnet for subnet in (public, *private)
                 if found[subnet].get("VpcId") != params["VpcId"]]
    if elsewhere:
        raise RuntimeError(
            f"{', '.join(elsewhere)} is not a subnet of parameters.VpcId ({params['VpcId']}): "
            "the host, its security groups and the policy interceptor are all in one VPC"
        )
    zones = [found[subnet].get("AvailabilityZone") for subnet in private]
    if len(set(zones)) != 2:
        raise RuntimeError(
            f"parameters.PrivateSubnetIds are both in {zones[0]}: the policy interceptor "
            "runs in two availability zones"
        )
    return {
        "vpc_id": params["VpcId"], "public_subnet": public,
        "zone": found[public]["AvailabilityZone"],
        "private_subnets": dict(zip(private, zones, strict=True)),
        "s3_prefix_list": params["S3PrefixListId"],
    }


def parameters(cfg: dict, state: dict | None = None) -> list[dict]:
    values = {
        **cfg["parameters"],
        # the host's own address, handed in from the addresses stack
        **host_address_parameters(cfg),
        "EnvName": cfg["environment"],
        "PolicyPrincipalSigningKey": "true",
        # the data volume (the host state stack's output) and the image this run
        # pinned — never values of the config
        **host_state.host_parameters(state or {}),
    }
    return [{"ParameterKey": k, "ParameterValue": str(v)} for k, v in values.items()]


def save(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    tmp.replace(path)


def release_commit(cfg: dict) -> str:
    """The commit this config deploys: `parameters.GitCommit`."""
    return cfg["parameters"]["GitCommit"]


def require_code_bundle(s3, cfg: dict, commit: str, account: str) -> None:
    """The first boot copies `bundles/<commit>.bundle` and its checksum out of CodeBucket
    and stops without them — some minutes into the stack's creation. Asked here instead,
    before anything is created. Read-only."""
    bucket = cfg["parameters"]["CodeBucket"]
    for key in (f"bundles/{commit}.bundle", f"bundles/{commit}.bundle.sha256"):
        try:
            s3.head_object(Bucket=bucket, Key=key, ExpectedBucketOwner=account)
        except ClientError as exc:
            if exc.response["Error"]["Code"] not in ("404", "NoSuchKey", "NotFound"):
                raise
            raise RuntimeError(
                f"s3://{bucket}/{key} does not exist: send the code bundle of {commit} "
                "first (platform/buildhost/buildhost.py send-bundle), from a checkout of "
                "that commit"
            ) from exc


def verify_checkout(commit: str, repo: Path = REPO) -> None:
    """Deploy only what the config names: the operator checkout is exactly that
    commit and carries nothing else (no modified, staged or untracked file)."""
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
        ).stdout

    if git("rev-parse", "HEAD").strip() != commit:
        raise RuntimeError("Operator checkout must be at parameters.GitCommit")
    dirty = git("status", "--porcelain", "--untracked-files=all").splitlines()
    if dirty:
        raise RuntimeError(
            f"Operator checkout is not clean ({len(dirty)} changed or untracked path(s), "
            f"first: {dirty[0].strip()}); deploy from a fresh checkout of the release"
        )


def stack_or_none(cfn, name: str):
    try:
        return cfn.describe_stacks(StackName=name)["Stacks"][0]
    except ClientError as exc:
        error = exc.response["Error"]
        if error["Code"] == "ValidationError" and "does not exist" in error["Message"]:
            return None
        raise


def wait_stack(cfn, name: str) -> dict:
    deadline = time.monotonic() + 5400
    previous = None
    while time.monotonic() < deadline:
        stack = cfn.describe_stacks(StackName=name)["Stacks"][0]
        status = stack["StackStatus"]
        if status != previous:
            print(f"{name}: {status}", flush=True)
            previous = status
        if status in ("CREATE_COMPLETE", "UPDATE_COMPLETE"):
            return stack
        if "FAILED" in status or "ROLLBACK" in status or status == "DELETE_COMPLETE":
            raise RuntimeError(f"{status}: inspect CloudFormation events; no automatic deletion")
        time.sleep(15)
    raise TimeoutError("Stack still pending; rerun apply to resume")


def nlb_stack_name(cfg: dict) -> str:
    return f"launchpad-cn-console-nlb-{cfg['environment']}"


def owned_host(cfn, cfg: dict, state: dict):
    """Only recover a lost create response with this run's persisted identity."""
    stack = stack_or_none(cfn, cfg["stack_name"])
    if stack:
        tags = {tag["Key"]: tag["Value"] for tag in stack.get("Tags", [])}
        owned = stack["StackId"] == state.get("stack_id")
        recovering = (
            not state.get("stack_id")
            and state.get("host_create_token")
            and tags.get("launchpad:deployment") == state["host_create_token"]
            and tags.get("launchpad:config") == state.get("config_sha256")
            and tags.get("launchpad:release") == state.get("commit")
        )
        if not (owned or recovering):
            raise RuntimeError("Host stack already exists and is not owned by this state file")
    elif state.get("stack_id"):
        raise RuntimeError("Recorded host stack is missing; inspect before creating a replacement")
    return stack


def validate_host_resume(cfg: dict, stack: dict, state: dict | None = None) -> None:
    """Hardware repairs may replace the instance; deployment identity must not drift.
    With `state`, that includes where the host's data is and the image it runs."""
    current = {p["ParameterKey"]: p["ParameterValue"] for p in stack.get("Parameters", [])}
    # the host template's own defaults for parameters a config may leave out
    # (the address parameters are empty on a host stack that owns its
    # address — and absent on a stack whose template has none)
    template_defaults = dict.fromkeys(
        (*UNIFIED_SIGN_IN_PARAMETERS, *HOST_ADDRESS_PARAMETERS, "ModelKeyParameter"), "")
    expected = {
        **template_defaults, "ConsolePort": "8443", "TlsMode": "selfsigned",
        **cfg["parameters"], **host_address_parameters(cfg), "EnvName": cfg["environment"],
        "PolicyPrincipalSigningKey": "true",
    }
    expected["ConsolePort"] = str(int(expected["ConsolePort"]))
    protected = {
        "EnvName", "ConsolePort", "TlsMode", "CodeBucket", "GitCommit",
        "ConsolePasswordParameter",
        # which parameter the role may read the model gateway's key from (none: empty)
        "ModelKeyParameter",
        "PolicyPrincipalSigningKey",
        *UNIFIED_SIGN_IN_PARAMETERS,
        # where the host is: a stack is never resumed into another VPC or subnet
        *NETWORK_PARAMETERS,
        # COA's entry trusts this address: a stack is never resumed onto another one, nor
        # from owning its address to being handed one
        *HOST_ADDRESS_PARAMETERS,
    }
    pinned = host_state.host_parameters(state or {})
    expected.update(pinned)
    protected |= set(pinned)
    mismatches = [
        key for key in sorted(protected)
        if current.get(key, template_defaults.get(key)) != str(expected[key])
    ]
    if mismatches:
        raise RuntimeError(
            "Owned host deployment parameters changed: " + ", ".join(mismatches)
            + "; restore the recorded deployment configuration before resuming"
        )


def ensure_host_stack(cfn, cfg: dict, state: dict, path: Path, template_url: str) -> str:
    stack = owned_host(cfn, cfg, state)
    if stack:
        state["stack_id"] = stack["StackId"]
    else:
        state.setdefault("host_create_token", str(uuid.uuid4()))
        save(path, state)
        response = cfn.create_stack(
            StackName=cfg["stack_name"],
            TemplateURL=template_url,
            Parameters=parameters(cfg, state),
            Capabilities=["CAPABILITY_NAMED_IAM"],
            ClientRequestToken=state["host_create_token"],
            Tags=[
                {"Key": "launchpad:deployment", "Value": state["host_create_token"]},
                {"Key": "launchpad:config", "Value": state["config_sha256"]},
                {"Key": "launchpad:release", "Value": state["commit"]},
            ],
            OnFailure="DO_NOTHING",
        )
        state["stack_id"] = response["StackId"]
    save(path, state)
    return state["stack_id"]


def owned_nlb(cfn, cfg: dict, state: dict):
    """Read-only preflight; recover a lost create response using a persisted run token."""
    stack = stack_or_none(cfn, nlb_stack_name(cfg))
    if stack:
        tags = {tag["Key"]: tag["Value"] for tag in stack.get("Tags", [])}
        owned = stack["StackId"] == state.get("nlb_stack_id")
        recovering = (
            not state.get("nlb_stack_id")
            and state.get("nlb_create_token")
            and tags.get("launchpad:deployment") == state["nlb_create_token"]
            and tags.get("launchpad:host-stack") == state.get("stack_id")
        )
        if not (owned or recovering):
            raise RuntimeError("NLB stack already exists and is not owned by this state file")
    elif state.get("nlb_stack_id"):
        raise RuntimeError("Recorded NLB stack is missing; inspect before creating a replacement")
    return stack


def ensure_console_entry(cfn, cfg: dict, outputs: dict, state: dict, path: Path) -> dict:
    """Provision the NLB template on the configured address and return the console origin."""
    if cfg.get("console_entry", "direct") == "direct":
        return outputs
    stack = owned_nlb(cfn, cfg, state)
    if stack:
        state["nlb_stack_id"] = stack["StackId"]
        save(path, state)
        stack = wait_stack(cfn, stack["StackId"])
    # The load balancer stands in the host's VPC and public subnet: the two the config
    # names, which the host stack was given too. The host and its security group are the
    # host stack's own resources.
    values = {key: cfg["parameters"][key] for key in ("VpcId", "PublicSubnetId")}
    for param, logical in (
        ("InstanceId", "Instance"), ("InstanceSecurityGroupId", "ConsoleSecurityGroup"),
    ):
        values[param] = cfn.describe_stack_resource(
            StackName=state["stack_id"], LogicalResourceId=logical,
        )["StackResourceDetail"]["PhysicalResourceId"]
    if values["InstanceId"] != outputs["InstanceId"]:
        raise RuntimeError("NLB target differs from the recorded host")
    port = str(cfg["parameters"].get("ConsolePort", "8443"))
    values.update(
        InstancePort=port, ListenerPort=port,
        **nlb_access(cfg, state),
        # named even though OpenToInternet admits it already: an allowlisted entry keeps it
        IdentityProviderCidr=cfg["parameters"]["IdentityProviderCidr"],
        # the address of the addresses stack; an owned NLB on another address is refused below
        EipAllocationId=cfg["console_address"]["allocation_id"],
        StaticIpAddress=cfg["console_address"]["ip_address"],
    )
    if not stack:
        state.setdefault("nlb_create_token", str(uuid.uuid4()))
        save(path, state)
        response = cfn.create_stack(
            StackName=nlb_stack_name(cfg),
            TemplateBody=(REPO / "infra/ec2/launchpad-console-nlb.yaml").read_text(),
            Parameters=[{"ParameterKey": k, "ParameterValue": v} for k, v in values.items()],
            ClientRequestToken=state["nlb_create_token"],
            Tags=[
                {"Key": "launchpad:deployment", "Value": state["nlb_create_token"]},
                {"Key": "launchpad:host-stack", "Value": state["stack_id"]},
                {"Key": "launchpad:release", "Value": state["commit"]},
            ],
            OnFailure="DO_NOTHING",
        )
        state["nlb_stack_id"] = response["StackId"]
    else:
        current = {p["ParameterKey"]: p["ParameterValue"] for p in stack["Parameters"]}
        if values.keys() - current.keys():
            raise RuntimeError("Owned NLB is missing required parameters; inspect its template")
        replacement_keys = {"InstanceId", "InstanceSecurityGroupId"}
        incompatible = [
            key for key, value in values.items()
            if key not in replacement_keys and current.get(key) != value
        ]
        if incompatible:
            raise RuntimeError(
                "Owned NLB network/access parameters changed: " + ", ".join(incompatible)
                + "; reconcile explicitly before resuming (the public address is retained)"
            )
        if any(current.get(key) != values[key] for key in replacement_keys):
            attempt = {
                "token": str(uuid.uuid4()), "stack_id": state["nlb_stack_id"],
                "instance_id": outputs["InstanceId"],
                "previous_parameters": {key: current[key] for key in replacement_keys},
                "parameters": {key: values[key] for key in replacement_keys},
            }
            state.setdefault("nlb_update_attempts", []).append(attempt)
            save(path, state)
            cfn.update_stack(
                StackName=state["nlb_stack_id"], UsePreviousTemplate=True,
                Parameters=[
                    {"ParameterKey": key, "ParameterValue": values[key]}
                    if key in replacement_keys else {"ParameterKey": key, "UsePreviousValue": True}
                    for key in current
                ],
                ClientRequestToken=attempt["token"],
            )
            stack = wait_stack(cfn, state["nlb_stack_id"])
            attempt["status"] = stack["StackStatus"]
    save(path, state)
    stack = wait_stack(cfn, state["nlb_stack_id"])
    current = {p["ParameterKey"]: p["ParameterValue"] for p in stack["Parameters"]}
    if any(current.get(key) != value for key, value in values.items()):
        raise RuntimeError("Owned NLB parameters differ from the current host after reconciliation")
    for attempt in state.get("nlb_update_attempts", []):
        if not attempt.get("status") and attempt["stack_id"] == state["nlb_stack_id"]:
            if all(current[key] == value for key, value in attempt["parameters"].items()):
                attempt["status"] = stack["StackStatus"]
    nlb = {o["OutputKey"]: o["OutputValue"] for o in stack["Outputs"]}
    state["nlb_outputs"] = nlb
    save(path, state)
    return {
        **outputs,
        "DirectConsoleUrl": outputs["ConsoleUrl"],
        "ConsoleUrl": nlb["ConsoleUrl"],
        "NlbDnsName": nlb["NlbDnsName"],
        "NlbStaticIp": nlb["StaticIp"],
    }


def verify_console_entry(elb, cfg: dict, outputs: dict, state: dict, *, timeout=600) -> dict:
    """A created load balancer is not sufficient: check target, public route and auth."""
    target = {
        "Id": outputs["InstanceId"],
        "Port": int(cfg["parameters"].get("ConsolePort", "8443")),
    }
    deadline = time.monotonic() + timeout
    last = "waiting for target"
    # This distribution uses self-signed TLS; hostname SANs are checked on the host.
    with httpx.Client(verify=False, timeout=15, trust_env=False) as client:
        while time.monotonic() < deadline:
            rows = elb.describe_target_health(
                TargetGroupArn=state["nlb_outputs"]["TargetGroupArn"], Targets=[target],
            )["TargetHealthDescriptions"]
            healthy = (
                len(rows) == 1 and rows[0]["Target"]["Id"] == target["Id"]
                and rows[0]["Target"]["Port"] == target["Port"]
                and rows[0]["TargetHealth"]["State"] == "healthy"
            )
            last = json.dumps(rows)
            if healthy:
                try:
                    health = client.get(outputs["ConsoleUrl"] + "/api/health")
                    protected = client.get(outputs["ConsoleUrl"] + "/api/agents")
                    if protected.status_code != 401:
                        raise RuntimeError("Public console auth check did not return 401")
                    if health.status_code == 200 and health.json().get("status") == "ok":
                        return {"target": target, "health": "ok", "unauthenticated_status": 401}
                    last = f"Public health returned {health.status_code}"
                except (httpx.TransportError, ValueError) as exc:
                    last = str(exc)
            time.sleep(15)
    raise TimeoutError(f"NLB is not ready; resume apply after diagnosis: {last}")


def wait_ssm(ssm, instance: str, cid: str) -> dict:
    deadline = time.monotonic() + 1900
    while time.monotonic() < deadline:
        try:
            result = ssm.get_command_invocation(CommandId=cid, InstanceId=instance)
        except ssm.exceptions.InvocationDoesNotExist:
            time.sleep(5)
            continue
        if result["Status"] not in ("Pending", "InProgress", "Delayed", "Cancelling"):
            return {
                k: result.get(k)
                for k in ("CommandId", "Status", "StandardOutputContent", "StandardErrorContent")
            }
        time.sleep(5)
    raise TimeoutError("SSM still pending; rerun apply to resume")


def command_context(key: str, state: dict) -> dict:
    """The instance and script digest saved with the command ``state[key]`` names."""
    context = state.get(f"{key}_context") or {}
    if context.get("command_id") != state[key] or not context.get("instance_id"):
        raise RuntimeError(f"Invalid saved {key} target; inspect deployment state")
    return context


def record_command(key: str, context: dict, evidence: dict, state: dict, path: Path) -> None:
    """Keep each attempt's result, even after a replacement overwrites the latest evidence."""
    digest = hashlib.sha256(context["command_id"].encode()).hexdigest()[:20]
    evidence_path = path.parent / "commands" / f"{key}-{digest}.json"
    save(evidence_path, {**context, **evidence})
    history = state.setdefault("command_history", [])
    if not any(row["command_id"] == context["command_id"] for row in history):
        history.append({
            **context, "kind": key, "status": evidence["Status"],
            "evidence": str(evidence_path),
        })
    save(path, state)


def run_ssm(
    ssm, instance: str, script: str, state: dict, path: Path, *, fresh: bool = False,
) -> dict:
    """Resume installation; serialize, then replace any older readiness command."""
    key = "verification_command" if fresh else "policy_command"
    evidence_name = "deployment-verification.json" if fresh else "policy-install.json"
    context_key = f"{key}_context"
    script_sha256 = hashlib.sha256(script.encode()).hexdigest()
    cid = state.get(key)
    if cid:
        context = command_context(key, state)
        replace = (
            fresh or context["instance_id"] != instance
            or context.get("script_sha256") != script_sha256
        )
        if replace:
            # Always settle on the original target. A replaced instance must never
            # be asked for another instance's invocation, nor overlap its installer.
            previous = wait_ssm(ssm, context["instance_id"], cid)
            record_command(key, context, previous, state, path)
            state.pop(key)
            state.pop(context_key)
            save(path, state)
            cid = None
    if not cid:
        cid = ssm.send_command(
            InstanceIds=[instance],
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": [script], "executionTimeout": ["1800"]},
            Comment="Launchpad CN release: readiness" if fresh else
                    "Launchpad CN release: install and verify policy engine",
        )["Command"]["CommandId"]
        state[key] = cid
        context = {
            "command_id": cid, "instance_id": instance, "script_sha256": script_sha256,
        }
        state[context_key] = context
        save(path, state)
    evidence = wait_ssm(ssm, instance, cid)
    record_command(key, context, evidence, state, path)
    save(path.with_name(evidence_name), evidence)
    if evidence["Status"] != "Success":
        state.pop(key, None)
        state.pop(context_key, None)
        save(path, state)
        raise RuntimeError(f"Host command failed; inspect {evidence_name}, then resume")
    return evidence


def verification_script(cfg: dict, outputs: dict, state: dict) -> str:
    expected = {
        **policy_settings(cfg, outputs),
        "commit": state["commit"],
        "account_id": cfg["account_id"],
        "region": cfg["region"],
        "env_name": cfg["environment"],
        "console_entry": cfg.get("console_entry", "direct"),
        # the data pages: the host forwards to this origin and the entry answers it
        "coa_entry_origin": cfg["parameters"]["CoaEntryOrigin"],
    }
    if outputs.get("PublicIp"):
        # ... and calls it from the address COA's entry was told is the console host: the
        # one handed in (config host_address), really associated with this instance
        expected["host_address"] = outputs["PublicIp"]
    pinned = host_state.host_parameters(state)
    if pinned.get("DataVolumeId"):
        # the ledger is on the data volume
        expected["data_volume_id"] = pinned["DataVolumeId"]
    return (
        "cd /home/ubuntu/launchpad/backend && "
        "/home/ubuntu/launchpad/backend/.venv/bin/python -B "
        "../scripts/verify_deployment_host.py --expected "
        + shlex.quote(json.dumps(expected))
    )


def environment_stack_names(cfg: dict) -> list[str]:
    """The CDK stacks the new host deploys for this environment (all suffixed)."""
    env = cfg["environment"]
    return [f"launchpad-base-{env}", f"launchpad-memory-{env}", memory_domain_stack_name(cfg)]


def memory_domain_stack_name(cfg: dict) -> str:
    return f"launchpad-memory-domain-{cfg['environment']}"


def memory_domain_outputs(cfn, cfg: dict) -> dict:
    name = memory_domain_stack_name(cfg)
    stack = stack_or_none(cfn, name)
    if stack is None:
        raise RuntimeError(f"Memory domain stack {name} is missing")
    return {o["OutputKey"]: o["OutputValue"] for o in stack["Outputs"]}


def interceptor_network_settings(outputs: dict) -> dict:
    """Where the back end attaches the interceptor function: the host stack's two outputs,
    as the settings `policy_interceptor.network` reads. The back end looks nothing up by
    tag — the subnets may be the operator's, and carry none of ours."""
    subnets = [s for s in str(outputs.get("PolicySubnetIds") or "").split(",") if s]
    group = str(outputs.get("PolicyInterceptorSecurityGroupId") or "")
    if len(subnets) != 2 or not group:
        raise RuntimeError(
            "The host stack has no PolicySubnetIds (two subnets) and "
            "PolicyInterceptorSecurityGroupId outputs: the policy interceptor has no "
            "network to be attached to"
        )
    return {
        "policy_interceptor_subnet_ids": subnets,
        "policy_interceptor_security_group_id": group,
    }


def model_key_settings(cfg: dict) -> dict:
    """The operator's parameter with the model gateway's key, as the back end's setting
    (`model_key_parameter`) — only when the config names one. It is not passed through the
    host's UserData: a change there would restart every deployed host."""
    name = cfg["parameters"].get("ModelKeyParameter", "")
    return {"model_key_parameter": name} if name else {}


def policy_settings(cfg: dict, outputs: dict) -> dict:
    return {
        **model_key_settings(cfg),
        "public_base_url": outputs["ConsoleUrl"],
        "policy_gateway_interceptor": True,
        **interceptor_network_settings(outputs),
        "policy_principal_kms_key_id": outputs["PolicyPrincipalKeyArn"],
        "policy_hub_role_arn": (
            f"arn:aws-cn:iam::{cfg['account_id']}:role/{outputs['OpsRoleName']}"
        ),
        "policy_engine_endpoints": [f"{outputs['PrivateIp']}:{p}" for p in (7443, 7444)],
    }


def policy_script(cfg: dict, outputs: dict, state: dict) -> str:
    args = [
        state["artifact_uri"],
        state["artifact_sha256"],
        state["commit"],
        cfg["region"],
        json.dumps(policy_settings(cfg, outputs)),
    ]
    if outputs.get("DirectConsoleUrl"):
        args.append(str(ipaddress.IPv4Address(urlsplit(outputs["DirectConsoleUrl"]).hostname)))
    return "bash /home/ubuntu/launchpad/scripts/install_policy_host.sh " + shlex.join(args)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("plan", "apply", "status"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    cfg = read_config(args.config.resolve())
    session = boto3.Session(profile_name=cfg.get("profile"), region_name=cfg["region"])
    actual = session.client("sts").get_caller_identity()["Account"]
    if actual != cfg["account_id"]:
        raise RuntimeError("AWS credential account does not match account_id")
    cfn, s3, ssm, ec2 = (session.client(n) for n in ("cloudformation", "s3", "ssm", "ec2"))
    state = json.loads(args.state.read_text()) if args.state.exists() else {}
    signature = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()
    if state and state.get("config_sha256") != signature:
        raise RuntimeError("State belongs to a different config; do not reuse it")
    stack = stack_or_none(cfn, cfg["stack_name"])
    if args.operation == "status":
        print(
            json.dumps({"state": state, "stack_status": stack and stack["StackStatus"]}, indent=2)
        )
        return
    commit = release_commit(cfg)
    verify_checkout(commit)
    if state and state.get("commit") != commit:
        raise RuntimeError("State belongs to another commit than parameters.GitCommit")
    artifact = Path(cfg["engine_artifact"])
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    # Independent checksum is mandatory, generated by make policy-engine-artifact.
    expected = Path(str(artifact) + ".sha256").read_text().split()[0]
    if digest != expected:
        raise RuntimeError("Engine artifact checksum mismatch")
    stack = owned_host(cfn, cfg, state)
    if stack:
        validate_host_resume(cfg, stack, state)
    if not stack and not cfg.get("host_rebuild"):
        for name in environment_stack_names(cfg):
            if stack_or_none(cfn, name):
                raise RuntimeError(
                    f"Environment resource stack {name} already exists; use a new name "
                    "(or, for a new host on this environment's data, host_rebuild: true)"
                )
    nlb = owned_nlb(cfn, cfg, state) if cfg.get("console_entry") == "public_nlb" else None
    console_address = (
        require_console_address(ec2, cfg, nlb)
        if cfg.get("console_entry") == "public_nlb" else None
    )
    host_address = require_host_address(ec2, cfg, stack)
    # Read-only: the subnets are the VPC's, and which zone the host — and so its data
    # volume — is in.
    network = require_network(ec2, cfg)
    s3.head_bucket(Bucket=cfg["release_bucket"], ExpectedBucketOwner=actual)
    if not stack:
        require_code_bundle(s3, cfg, commit, actual)
    name = cfg["parameters"].get("ConsolePasswordParameter")
    if name:
        parameter = ssm.get_parameter(Name=name, WithDecryption=False)["Parameter"]
        if parameter["Type"] != "SecureString":
            raise ValueError("ConsolePasswordParameter must reference an SSM SecureString")
    require_model_key_parameter(ssm, cfg)
    require_sign_in_sources(session, ssm, cfg)
    # Read-only: where the host's data is. A state stack that exists must be this
    # environment's, complete, and its volume free or attached to this very host.
    host_instance = next(
        (o["OutputValue"] for o in (stack or {}).get("Outputs") or []
         if o["OutputKey"] == "InstanceId"), None,
    )
    if host_instance:
        state["host_instance_id"] = host_instance
    planned_state = host_state.inspect_state(
        cfn, ec2, cfg, state, host_instance, zone=network["zone"],
    )
    ami_id = host_state.resolve_ami(ssm, cfg, state, stack)
    print(
        json.dumps(
            {
                "account": actual,
                "region": cfg["region"],
                "stack": cfg["stack_name"],
                "environment": cfg["environment"],
                "commit": commit,
                "artifact_sha256": digest,
                "existing_default_environment": "preserved",
                "network": network,
                "host_state": planned_state or {
                    "stack": host_state.state_stack_name(cfg), "exists": False,
                    "will_create": host_state.state_parameters(cfg, network["zone"]),
                },
                "host_rebuild": bool(cfg.get("host_rebuild")),
                "ami_id": ami_id,
                "opensearch": memory_domain_stack_name(cfg),
                "sign_in": {
                    "unified": cfg["parameters"]["UnifiedSignInSecretName"],
                    "console_certificate": cfg["parameters"]["ConsoleTlsSecretName"],
                },
                "console_entry": cfg.get("console_entry", "direct"),
                "nlb_stack": nlb_stack_name(cfg) if cfg.get("console_entry") == "public_nlb"
                else None,
                "console_address": console_address,
                "host_address": host_address
                or "the host stack's own Elastic IP (the config has no host_address)",
                "console_access": "all IPv4 sources through NLB"
                if cfg.get("console_entry") == "public_nlb"
                else cfg["parameters"]["AllowedCidr"],
            },
            indent=2,
        ),
        flush=True,
    )
    if args.operation == "plan":
        return
    if not state:
        state = {"config_sha256": signature, "commit": commit}
        save(args.state, state)
    state["status"] = "deploying"
    state["network"] = network
    # the image is decided once and kept: a resume, and every later update, uses this id
    state["ami_id"] = ami_id
    save(args.state, state)
    # The host state stack first: the host stack takes its volume, bucket and key as
    # parameters. Created if absent, termination protection on, everything read back.
    host_state.ensure_state_stack(
        cfn, ec2, cfg, state, args.state, zone=network["zone"], save=save,
        wait_stack=wait_stack,
    )
    prefix = f"releases/{commit}/{cfg['environment']}"
    template_key = f"{prefix}/launchpad-cn-ec2.yaml"
    s3.upload_file(
        str(REPO / "infra/ec2/launchpad-cn-ec2.yaml"),
        cfg["release_bucket"],
        template_key,
        ExtraArgs={"ServerSideEncryption": "AES256"},
    )
    # Regional S3 URL; CloudFormation uses the caller's access to the private object.
    url = f"https://{cfg['release_bucket']}.s3.{cfg['region']}.amazonaws.com.cn/{template_key}"
    host_id = ensure_host_stack(cfn, cfg, state, args.state, url)
    stack = wait_stack(cfn, host_id)
    validate_host_resume(cfg, stack, state)
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack["Outputs"]}
    # The stack is complete: only now termination protection (a protected instance
    # cannot be removed by the rollback of its own failed creation), stack and instance,
    # each read back; and the data volume is attached to this host and stays when it goes.
    state["host_instance_id"] = outputs["InstanceId"]
    state["termination_protection"] = host_state.protect_host(
        cfn, ec2, host_id, outputs["InstanceId"],
    )
    state["data_volume"] = host_state.verify_data_volume(
        ec2, state["host_state"]["outputs"]["DataVolumeId"], outputs["InstanceId"],
    )
    save(args.state, state)
    outputs = ensure_console_entry(cfn, cfg, outputs, state, args.state)
    outputs.update(memory_domain_outputs(cfn, cfg))
    base = cfn.describe_stacks(StackName=f"launchpad-base-{cfg['environment']}")["Stacks"][0]
    bucket = next(
        o["OutputValue"] for o in base["Outputs"] if o["OutputKey"] == "ArtifactsBucketName"
    )
    key = f"policy-engine/{commit}/{artifact.name}"
    s3.upload_file(str(artifact), bucket, key, ExtraArgs={"ServerSideEncryption": "AES256"})
    state.update(artifact_uri=f"s3://{bucket}/{key}", artifact_sha256=digest)
    state["outputs"] = outputs
    save(args.state, state)
    result = run_ssm(
        ssm, outputs["InstanceId"], policy_script(cfg, outputs, state), state, args.state
    )
    state["policy_install"] = result["Status"]
    readiness = run_ssm(
        ssm, outputs["InstanceId"], verification_script(cfg, outputs, state),
        state, args.state, fresh=True,
    )
    state["host_check"] = readiness["Status"]
    if cfg.get("console_entry") == "public_nlb":
        state["console_check"] = verify_console_entry(
            session.client("elbv2"), cfg, outputs, state,
        )
    state["status"] = "platform_ready"
    save(args.state, state)
    print(f"Platform ready: {outputs['ConsoleUrl']}")


if __name__ == "__main__":
    main()
