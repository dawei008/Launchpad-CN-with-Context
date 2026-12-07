#!/usr/bin/env python3
"""Create, verify and read the VPC stack of an environment, or check a VPC the operator already has.

One environment lives in one VPC. Either this tool creates it (network.yaml: two
availability zones with a public and a private subnet in each, one NAT gateway,
the gateway and interface endpoints), or the operator names a VPC they already
have and this tool checks, reading only, that the environment can be installed
into it. Both ways end in the same values under the same names; the data
service, the console host and the build host are handed those and create no
network themselves.

    network.py plan   --stack-name lpcoa-v3-vpc --region cn-northwest-1 --account-id <id> --vpc-cidr 10.1.0.0/16
    network.py deploy --stack-name ... --region ... --account-id <id> --vpc-cidr 10.1.0.0/16
    network.py verify --stack-name ... --region ... --account-id <id>
    network.py vars   --stack-name ... --region ... --account-id <id> --output <file outside the repository>
    network.py given  --region ... --account-id <id> --vpc-id vpc-... \\
        --public-subnet-ids subnet-...,subnet-... --private-subnet-ids subnet-...,subnet-... \\
        --execute-api-vpc-endpoint-id vpce-... [--egress-cidr <address>/32] [--output <file outside the repository>]

Nothing has a default: the stack name (or the VPC), the region and the account
must be given, and the credentials in use must belong to that account. `plan`,
`verify`, `vars` and `given` only read. `deploy` creates the stack when it does
not exist and turns on its termination protection; it never updates or deletes
anything.

`given` changes nothing in the operator's VPC: it creates nothing, tags nothing
and writes no route. It reports every requirement the VPC does not meet, each
with the resource that misses it and what to do about it, and exits 1; when all
are met and --output is given it writes the values. `verify` asks the same of
the stack's own VPC, so what is accepted of ours is what is asked of theirs.

`vars` and `given --output` write the values as the variables their readers
use: the data service's own (SCL_VPC_..., turned into its context by
coa/scripts/lib/cdk-context.sh) and the two the console's deployment is given.
The stack's file has nine lines. A given VPC's has eight: no route is written
into an operator's route tables, so their ids are not handed on.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / "network.yaml"

# The helpers of the addresses stack's tool, which also asks the repository's two refusal
# lists (platform/guard, asked through coa/scripts/lib/deploy_target.py, and the rules of the wiring tool).
sys.path.insert(0, str(HERE.parent / "addresses"))
from addresses import (  # noqa: E402
    ENVIRONMENT_CHECKS,
    READY,
    Refused,
    describe_stack,
    guard,
    require_names,
    run_aws,
    stack_after_wait,
    stack_outputs,
)

__all__ = ["ENVIRONMENT_CHECKS", "guard"]

# lpcoa-<environment>-vpc: the integration layer's prefix, never a product's.
STACK_NAME = re.compile(r"lpcoa-([a-z][a-z0-9]{0,11})-vpc")
# The one rule about names that applies to a VPC the operator gives: it comes with no
# environment name, and nothing of this repository is deployed outside the China partition.
REGION_CHECK = "region.shape"
OUTPUTS = (
    "VpcId", "VpcCidr", "AvailabilityZones", "PublicSubnetIds", "PrivateSubnetIds",
    "PrivateRouteTableIds", "NatEgressCidr", "ExecuteApiVpcEndpointId",
)  # fmt: skip
# The ranges a VPC is given: RFC 1918 and the shared address space (RFC 6598).
VPC_RANGES = tuple(
    ipaddress.ip_network(block) for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")
)
# An interface endpoint with private DNS answers, inside the VPC, for its service's whole domain.
# A host name under that domain that ANOTHER endpoint service serves then resolves to nothing,
# unless that endpoint is in the VPC too (with private DNS). Listed here: the pairs in which the
# product connects to such a host name. service → ((the service that has to answer too, the host
# names it answers for, who connects to them), …); both are named without the region's prefix.
ANSWERS_UNDER = {
    "bedrock-agentcore": (
        (
            "bedrock-agentcore.gateway",
            "<gateway id>.gateway.bedrock-agentcore.<region>",
            "the console host reaches the environment's gateway under such a name (to register the tool catalogue, "
            "to read data through the console)",
        ),
    ),
}
_ENDPOINT_SERVICE = re.compile(r"(?:^|\.)com\.amazonaws\.[a-z0-9-]+\.(?P<service>[a-z0-9.-]+)$")
# An endpoint in one of these states answers no name any more.
_ENDPOINT_GONE = frozenset({"deleting", "deleted", "failed", "rejected", "expired"})


def unanswered_host_names(private_dns_services, where: str = "") -> list[str]:
    """What is wrong with a set of interface endpoint services that all have private DNS on.

    ``private_dns_services``: the services' names as the region spells them
    (``com.amazonaws.<region>.<service>``, some with a ``cn.`` in front).
    """
    by_service = {}
    for name in private_dns_services:
        matched = _ENDPOINT_SERVICE.search(str(name))
        if matched:
            by_service[matched.group("service")] = str(name)
    problems = []
    for service, pairs in ANSWERS_UNDER.items():
        if service not in by_service:
            continue
        for companion, pattern, who in pairs:
            if companion in by_service:
                continue
            full = by_service[service]
            other = f"{full}.{companion.removeprefix(service + '.')}" if companion.startswith(service + ".") else full.rsplit(service, 1)[0] + companion
            problems.append(
                f"{where}the interface endpoint for {full} has private DNS on and there is none for {other}: inside this "
                f"VPC a name like {pattern} resolves to nothing, and {who}. Create an interface endpoint for {other} "
                f"with private DNS on, or turn private DNS off on the endpoint for {full}"
            )
    return problems


# Two addresses of the build host, which goes into the first private subnet. Its file service
# listens on FILE_SERVICE_ADDRESS (image builds take their build inputs from there, and the
# address is part of the images' hashes), on an interface of its own; docker's bridge is
# pinned to DOCKER_BRIDGE, a documentation network no VPC routes. So a VPC may have docker's
# default network, with two exceptions: no range of it may overlap the bridge, and the
# host's own subnet may not contain the file service's address, which is then the subnet's
# router. The build host's tool refuses the same two.
DOCKER_BRIDGE = ipaddress.ip_network("192.0.2.0/24")
FILE_SERVICE_ADDRESS = ipaddress.ip_address("172.17.0.1")
BRIDGE_IN_USE = "the network of docker's bridge on the build host, which could then not reach the VPC's addresses in it"
# The four subnets of network.yaml are /24: a /22 is the smallest range that holds them.
VPC_PREFIXES = range(16, 23)
# What the components put into one private subnet, with room to spare: the data service's
# tasks, functions, databases and runtime, the build host, the policy interceptor.
FREE_ADDRESSES = 64
DEFAULT_ROUTE = "0.0.0.0/0"
IDS = {
    "vpc": re.compile(r"vpc-[0-9a-f]{8,17}"),
    "subnet": re.compile(r"subnet-[0-9a-f]{8,17}"),
    "endpoint": re.compile(r"vpce-[0-9a-f]{8,17}"),
    "route table": re.compile(r"rtb-[0-9a-f]{8,17}"),
}
# What one recorded egress address means when the private subnets have more than one way out.
MORE_THAN_ONE_WAY_OUT = (
    "the private subnets do not all leave from one address. --egress-cidr names one address block, and the "
    "console admits the sign-in service's sign-out notices from that block alone. With the console's entry "
    "open to everyone (the default) this changes nothing. With the entry limited to given sources, a sign-out "
    "notice that arrives from another address does not get through, and those sessions end at their own expiry."
)

Aws = Callable[..., subprocess.CompletedProcess]

NO_WAY_OUT = (
    "A VPC with endpoints only and no way out is not supported in this release: the hosts install from "
    "package mirrors, the build host pulls base images, and the sign-in service calls the console at its "
    "public address. Give the subnet a route for 0.0.0.0/0 to a NAT gateway (or to whatever the VPC "
    "leaves through), or name private subnets that have one."
)


def _json(aws: Aws, *arguments: str) -> dict:
    result = aws(*arguments, "--output", "json")
    if result.returncode != 0:
        raise Refused(f"aws {' '.join(arguments[:2])} failed: {result.stderr.strip()}")
    return json.loads(result.stdout or "{}")


class Asked(NamedTuple):
    """The VPC to examine: the operator's, or the one the stack reports."""

    vpc_id: str
    public_subnet_ids: tuple[str, ...]
    private_subnet_ids: tuple[str, ...]
    endpoint_id: str
    egress_cidr: str | None  # None: read it from the NAT gateway the private subnets leave through


# ---- what is asked, before any AWS call ----------------------------------------------------


def environment_of(stack_name: str) -> str:
    match = STACK_NAME.fullmatch(stack_name)
    if match is None:
        raise Refused(f"--stack-name must be lpcoa-<environment>-vpc (for example lpcoa-v3-vpc), got {stack_name!r}")
    return match[1]


def require_region(region: str) -> None:
    """The region rule alone, for a VPC that comes with no environment name."""
    ids = guard.Identifiers(
        region=region, launchpad_env="-", gateway_name="-", target_name="-", runtime_arn="-",
        coa_prefix="-", coa_env="-", identity_name="-",
    )  # fmt: skip
    check = {check.id: check for check in guard.static_checks(ids)}.get(REGION_CHECK)
    if check is None:
        # A renamed rule must not read as "nothing refused".
        raise Refused(f"the wiring tool no longer has the rule {REGION_CHECK}; update the platform tools")
    if not check.ok:
        raise Refused(f"refusing to run: {REGION_CHECK}: expected {check.expected}, got {check.actual!r}")


def require_vpc_cidr(text: str) -> None:
    try:
        block = ipaddress.ip_network(text)
    except ValueError as error:
        raise Refused(f"--vpc-cidr must be an IPv4 range such as 10.1.0.0/16, got {text!r} ({error})") from None
    if block.version != 4 or block.prefixlen not in VPC_PREFIXES:
        raise Refused(
            f"--vpc-cidr must be between /{VPC_PREFIXES[0]} and /{VPC_PREFIXES[-1]}, got {text!r}: "
            "the four subnets are /24 each"
        )
    if block.overlaps(DOCKER_BRIDGE):
        raise Refused(f"--vpc-cidr {text} overlaps {DOCKER_BRIDGE}: {BRIDGE_IN_USE}. Choose a range outside it")
    if not any(block.subnet_of(allowed) for allowed in VPC_RANGES):
        allowed = ", ".join(str(block) for block in VPC_RANGES)
        raise Refused(f"--vpc-cidr must be inside one of {allowed}, got {text!r}")


def _ids(flag: str, text: str, kind: str, count: int) -> tuple[str, ...]:
    found = tuple(text.split(","))
    if len(found) != count or len(set(found)) != count or not all(IDS[kind].fullmatch(item) for item in found):
        many = "one" if count == 1 else f"{count} different, separated by a comma"
        raise Refused(f"{flag} must be {kind} id(s) ({many}), got {text!r}")
    return found


def asked_of(args: argparse.Namespace) -> Asked:
    """The operator's VPC as the command line names it; shapes only."""
    (vpc_id,) = _ids("--vpc-id", args.vpc_id, "vpc", 1)
    public = _ids("--public-subnet-ids", args.public_subnet_ids, "subnet", 2)
    private = _ids("--private-subnet-ids", args.private_subnet_ids, "subnet", 2)
    if set(public) & set(private):
        raise Refused(
            f"--private-subnet-ids names a subnet that --public-subnet-ids names too "
            f"({', '.join(sorted(set(public) & set(private)))}): a subnet is one or the other"
        )
    (endpoint_id,) = _ids("--execute-api-vpc-endpoint-id", args.execute_api_vpc_endpoint_id, "endpoint", 1)
    if args.egress_cidr is not None:
        require_egress_cidr("--egress-cidr", args.egress_cidr)
    return Asked(vpc_id, public, private, endpoint_id, args.egress_cidr)


def egress_problem(text: str) -> str | None:
    """Why ``text`` is not one public address written as a /32; None when it is."""
    try:
        address = ipaddress.ip_network(text)
    except ValueError:
        return "is not an address"
    if "/" not in text or address.version != 4 or address.prefixlen != 32:
        return "is not one IPv4 address written as <address>/32"
    if any(address.subnet_of(private) for private in VPC_RANGES):
        return "is an address inside a VPC, not the public address the traffic arrives from"
    return None


def require_egress_cidr(flag: str, text: str) -> None:
    problem = egress_problem(text)
    if problem:
        raise Refused(f"{flag} {text!r} {problem}")


def require_account(aws: Aws, args: argparse.Namespace) -> None:
    if not re.fullmatch(r"\d{12}", args.account_id):
        raise Refused("--account-id must be the destination account's 12 digits")
    actual = _json(aws, "sts", "get-caller-identity", "--region", args.region).get("Account")
    if actual != args.account_id:
        raise Refused("the credentials in use do not belong to --account-id; nothing was read or changed")


# ---- examining a VPC: describe calls only --------------------------------------------------


def _by(rows: list[dict], key: str) -> dict[str, dict]:
    return {row[key]: row for row in rows if row.get(key)}


def _default_route(table: dict) -> dict | None:
    routes = table.get("Routes") or []
    return next((route for route in routes if route.get("DestinationCidrBlock") == DEFAULT_ROUTE), None)


def _target(route: dict) -> str:
    """What a route sends its traffic to, as the id AWS reports."""
    keys = (
        "NatGatewayId", "GatewayId", "TransitGatewayId", "NetworkInterfaceId", "InstanceId",
        "VpcPeeringConnectionId", "LocalGatewayId", "CarrierGatewayId", "CoreNetworkArn",
    )  # fmt: skip
    return next((route[key] for key in keys if route.get(key)), "an unknown target")


def _inside(inner: object, outer: object) -> bool:
    """Whether the range ``inner`` lies within the range ``outer``; false when either cannot be read."""
    try:
        return ipaddress.ip_network(str(inner)).subnet_of(ipaddress.ip_network(str(outer)))
    except (ValueError, TypeError):
        return False


def _admits_https(group: dict, block: ipaddress.IPv4Network) -> bool:
    """Whether the security group admits TCP 443 from every address of ``block``, by address range."""
    for rule in group.get("IpPermissions") or []:
        protocol = str(rule.get("IpProtocol"))
        ports = protocol == "-1" or (
            protocol in ("tcp", "6") and rule.get("FromPort", 0) <= 443 <= rule.get("ToPort", 65535)
        )
        if not ports:
            continue
        for source in rule.get("IpRanges") or []:
            try:
                if block.subnet_of(ipaddress.ip_network(source.get("CidrIp", ""))):
                    return True
            except (ValueError, TypeError):
                continue
    return False


def examine(aws: Aws, region: str, account_id: str, asked: Asked) -> tuple[list[str], dict[str, str]]:
    """What the VPC lacks for an environment to be installed into it, and what was read of it.

    Every problem names the resource and says what to do. The facts are complete only when
    there is no problem. Describe calls only; each asks about the resources named and, for
    the route tables, about the VPC's own.
    """
    problems: list[str] = []
    facts: dict[str, str] = {}

    # -- the VPC: here, the account's own, resolving names
    vpcs = _json(aws, "ec2", "describe-vpcs", "--region", region, "--filters", f"Name=vpc-id,Values={asked.vpc_id}")
    vpc = next(iter(vpcs.get("Vpcs", [])), None)
    if vpc is None:
        return [
            f"the VPC {asked.vpc_id} is not in this account and region ({account_id}, {region}): "
            "check --vpc-id, --region and the credentials in use"
        ], facts
    if vpc.get("OwnerId") != account_id:
        problems.append(
            f"the VPC {asked.vpc_id} belongs to the account {vpc.get('OwnerId')}, not to {account_id}: the "
            "environment and its VPC must be in the same account (a VPC shared from another account is not supported)"
        )
    facts["cidr"] = str(vpc.get("CidrBlock", ""))
    # Every range of the VPC, not only the subnets named: what the build host must reach may be in any of them.
    ranges = {vpc.get("CidrBlock"), *(row.get("CidrBlock") for row in vpc.get("CidrBlockAssociationSet") or [])}
    for text in sorted(filter(None, ranges)):
        try:
            overlaps = ipaddress.ip_network(text).overlaps(DOCKER_BRIDGE)
        except ValueError:
            continue
        if overlaps:
            problems.append(
                f"the VPC {asked.vpc_id} has the range {text}, which overlaps {DOCKER_BRIDGE}: {BRIDGE_IN_USE}. "
                "Name a VPC that has no range there"
            )
    for attribute, key, need in (
        ("enableDnsSupport", "EnableDnsSupport", "nothing in the VPC resolves a name without it"),
        ("enableDnsHostnames", "EnableDnsHostnames", "private DNS of endpoints and database host names need it"),
    ):  # fmt: skip
        answer = _json(
            aws, "ec2", "describe-vpc-attribute", "--region", region, "--vpc-id", asked.vpc_id, "--attribute", attribute
        )  # fmt: skip
        if (answer.get(key) or {}).get("Value") is not True:
            problems.append(f"the VPC {asked.vpc_id}: {attribute} is off ({need}): turn on this attribute of the VPC")

    # -- the four subnets: there, of this VPC, in two zones
    every = asked.public_subnet_ids + asked.private_subnet_ids
    rows = _json(
        aws, "ec2", "describe-subnets", "--region", region, "--filters", f"Name=subnet-id,Values={','.join(every)}"
    ).get("Subnets", [])  # fmt: skip
    subnets = _by(rows, "SubnetId")
    usable: dict[str, list[str]] = {"public": [], "private": []}
    for kind, ids in (("public", asked.public_subnet_ids), ("private", asked.private_subnet_ids)):
        for subnet_id in ids:
            subnet = subnets.get(subnet_id)
            if subnet is None:
                problems.append(
                    f"the {kind} subnet {subnet_id} is not in this account and region: check --{kind}-subnet-ids"
                )
            elif subnet.get("VpcId") != asked.vpc_id:
                problems.append(
                    f"the {kind} subnet {subnet_id} is in the VPC {subnet.get('VpcId')}, not in {asked.vpc_id}: "
                    f"name two {kind} subnets of this VPC"
                )
            else:
                usable[kind].append(subnet_id)
                if not _inside(subnet.get("CidrBlock"), facts["cidr"]):
                    # The one range handed on (SCL_VPC_CIDR_BLOCK) is the VPC's first.
                    problems.append(
                        f"the {kind} subnet {subnet_id} ({subnet.get('CidrBlock')}) is not in the VPC's first range "
                        f"{facts['cidr']}: it lies in a range added to the VPC later, and the data service admits "
                        "what comes from inside the VPC by its first range alone, so its own traffic from this "
                        f"subnet would be refused. Name four subnets inside {facts['cidr']}"
                    )

    def zone(subnet_id: str) -> str:
        return str(subnets[subnet_id].get("AvailabilityZone"))

    public, private = usable["public"], usable["private"]
    zones_agree = False
    if len(private) == 2 and zone(private[0]) == zone(private[1]):
        problems.append(
            f"the private subnets {private[0]} and {private[1]} are both in {zone(private[0])}: name two private "
            "subnets in two different availability zones (the databases need two)"
        )
    elif len(private) == 2 and len(public) == 2:
        zones_agree = {zone(item) for item in public} == {zone(item) for item in private}
        if not zones_agree:
            problems.append(
                f"the public subnets are in {', '.join(zone(item) for item in public)} and the private subnets in "
                f"{', '.join(zone(item) for item in private)}: name a public and a private subnet in each of "
                "the same two availability zones (the entry's load balancer and its tasks share a zone)"
            )
    for subnet_id in private:
        if subnets[subnet_id].get("MapPublicIpOnLaunch"):
            problems.append(
                f"the private subnet {subnet_id} gives every instance launched in it a public address: what is "
                "placed in a private subnet leaves through the NAT route and has none. For this subnet turn off "
                "auto-assign of public IPv4 addresses, or name another"
            )
        free = subnets[subnet_id].get("AvailableIpAddressCount")
        if not isinstance(free, int) or free < FREE_ADDRESSES:
            problems.append(
                f"the private subnet {subnet_id} has {free} free addresses: the environment needs at least "
                f"{FREE_ADDRESSES} in each private subnet; free some, or name a larger subnet"
            )

    # -- routes: public subnets to an internet gateway, private subnets out but not through one
    tables = _json(
        aws, "ec2", "describe-route-tables", "--region", region, "--filters", f"Name=vpc-id,Values={asked.vpc_id}"
    ).get("RouteTables", [])  # fmt: skip
    main = next((t for t in tables if any(a.get("Main") for a in t.get("Associations") or [])), None)

    def table_of(subnet_id: str) -> dict | None:
        """The table the subnet is associated with; the VPC's main table when it has none of its own."""
        own = (t for t in tables if any(a.get("SubnetId") == subnet_id for a in t.get("Associations") or []))
        return next(own, main)

    def routed(kind: str, subnet_id: str) -> tuple[str, dict | None]:
        """The subnet's name for a message, and its usable default route (a problem is added when there is none)."""
        table = table_of(subnet_id)
        if table is None:
            problems.append(f"the {kind} subnet {subnet_id} has no route table that can be read in {asked.vpc_id}")
            return f"the {kind} subnet {subnet_id}", None
        name = f"the {kind} subnet {subnet_id} (route table {table.get('RouteTableId')})"
        route = _default_route(table)
        if route is None:
            wanted = "to an internet gateway: add one" if kind == "public" else f"at all. {NO_WAY_OUT}"
            problems.append(f"{name} has no route for {DEFAULT_ROUTE} {wanted}")
        elif route.get("State") == "blackhole":
            problems.append(
                f"{name}: its route for {DEFAULT_ROUTE} is a blackhole (its target {_target(route)} no longer "
                "exists): point the route at a target that exists"
            )
            route = None
        return name, route

    for subnet_id in public:
        name, route = routed("public", subnet_id)
        if route is not None and not str(route.get("GatewayId", "")).startswith("igw-"):
            problems.append(
                f"{name} sends {DEFAULT_ROUTE} to {_target(route)}, not to an internet gateway: the load "
                "balancers and the console host are reached at public addresses, so name subnets whose "
                "default route goes to an internet gateway"
            )
    leaves: dict[str, str] = {}  # private subnet -> where its default route goes
    for subnet_id in private:
        name, route = routed("private", subnet_id)
        if route is None:
            continue
        if str(route.get("GatewayId", "")).startswith("igw-"):
            problems.append(
                f"{name} sends {DEFAULT_ROUTE} to the internet gateway {route['GatewayId']}: that makes it a "
                "public subnet. Name private subnets, whose default route goes to a NAT gateway"
            )
        else:
            leaves[subnet_id] = _target(route)

    # -- the address the private subnets reach the internet from
    if len(leaves) == 2:
        egress, ways = _egress(aws, region, asked, leaves, problems)
        facts["egress"] = egress or ""
        if ways:
            facts["egress_note"] = f"{ways}: {MORE_THAN_ONE_WAY_OUT}"

    # -- the execute-api interface endpoint
    endpoints = _json(
        aws, "ec2", "describe-vpc-endpoints", "--region", region,
        "--filters", f"Name=vpc-endpoint-id,Values={asked.endpoint_id}",
    ).get("VpcEndpoints", [])  # fmt: skip
    endpoint = next(iter(endpoints), None)
    name = f"the endpoint {asked.endpoint_id}"
    if endpoint is None:
        problems.append(f"{name} is not in this account and region: check --execute-api-vpc-endpoint-id")
    elif endpoint.get("VpcId") != asked.vpc_id:
        problems.append(
            f"{name} is in the VPC {endpoint.get('VpcId')}, not in {asked.vpc_id}: name (or create) the "
            "execute-api interface endpoint in this VPC"
        )
    else:
        kind, service = str(endpoint.get("VpcEndpointType")), str(endpoint.get("ServiceName"))
        if kind.lower() != "interface":
            problems.append(f"{name} is a {kind} endpoint ({service}): name the execute-api interface endpoint")
        elif service.rsplit(".", 1)[-1] != "execute-api":
            problems.append(f"{name} is for {service}: name the interface endpoint of the execute-api service")
        else:
            if endpoint.get("PrivateDnsEnabled") is not True:
                problems.append(
                    f"{name} has private DNS off: turn it on, the data service calls its private API "
                    "under the API's own host name"
                )
            if str(endpoint.get("State", "")).lower() != "available":
                problems.append(f"{name} is {endpoint.get('State')}: wait until it is available, or name one that is")
            group_ids = [group["GroupId"] for group in endpoint.get("Groups") or [] if group.get("GroupId")]
            groups = _json(
                aws, "ec2", "describe-security-groups", "--region", region,
                "--filters", f"Name=group-id,Values={','.join(group_ids)}",
            ).get("SecurityGroups", []) if group_ids else []  # fmt: skip
            listed = ", ".join(group_ids) or "(none)"
            for subnet_id in private:
                try:
                    block = ipaddress.ip_network(subnets[subnet_id].get("CidrBlock", ""))
                except ValueError:
                    problems.append(f"the private subnet {subnet_id} reports no IPv4 range that can be read")
                    continue
                if not any(_admits_https(group, block) for group in groups):
                    problems.append(
                        f"{name}: its security group {listed} does not admit TCP 443 from the private subnet "
                        f"{subnet_id} ({block}): add an inbound rule for TCP 443 from {block} (by address range: "
                        "the environment's own security groups do not exist yet)"
                    )

    # -- the VPC's other interface endpoints: none may take over a host name the product connects to
    others = _json(
        aws, "ec2", "describe-vpc-endpoints", "--region", region,
        "--filters", f"Name=vpc-id,Values={asked.vpc_id}",
    ).get("VpcEndpoints", [])  # fmt: skip
    problems += unanswered_host_names(
        row.get("ServiceName") for row in others
        if str(row.get("VpcEndpointType", "")).lower() == "interface" and row.get("PrivateDnsEnabled") is True
        and str(row.get("State", "")).lower() not in _ENDPOINT_GONE
    )  # fmt: skip

    # -- S3's prefix list: the policy interceptor's security group lets it out to S3 only
    prefix_list_name = f"com.amazonaws.{region}.s3"
    lists = _json(
        aws, "ec2", "describe-prefix-lists", "--region", region,
        "--filters", f"Name=prefix-list-name,Values={prefix_list_name}",
    ).get("PrefixLists", [])  # fmt: skip
    if len(lists) != 1 or not str(lists[0].get("PrefixListId", "")).startswith("pl-"):
        problems.append(
            f"the prefix list {prefix_list_name} cannot be read ({len(lists)} found): S3's prefix list of "
            f"the region is needed, check --region ({region})"
        )
    else:
        facts["s3_prefix_list"] = lists[0]["PrefixListId"]

    # -- the order every later step relies on: the first public and the first private subnet
    #    share a zone. The public subnets keep the order they were given in (the first is where
    #    the load balancers and the console host go); the zones and the private subnets follow.
    if zones_agree:
        zones = [zone(item) for item in public]
        facts["zones"] = ",".join(zones)
        facts["public"] = ",".join(public)
        facts["private"] = ",".join(sorted(private, key=lambda item: zones.index(zone(item))))
        first = facts["private"].split(",")[0]
        try:
            holds = FILE_SERVICE_ADDRESS in ipaddress.ip_network(subnets[first].get("CidrBlock", ""))
        except ValueError:
            holds = False
        if holds:
            problems.append(
                f"the private subnet {first} ({subnets[first]['CidrBlock']}) contains {FILE_SERVICE_ADDRESS}: the "
                "build host is placed in the first private subnet (the one in the first public subnet's zone) and "
                "its file service listens on that address, which in this subnet is the router's. Name another "
                "private subnet in that zone, or give the public subnets in the other order"
            )
        facts["private_route_tables"] = ",".join(
            dict.fromkeys(str((table_of(item) or {}).get("RouteTableId")) for item in facts["private"].split(","))
        )
    return problems, facts


def _egress(
    aws: Aws, region: str, asked: Asked, leaves: dict[str, str], problems: list[str]
) -> tuple[str | None, str | None]:
    """The public address the private subnets leave from, as a /32, and what was seen of a second way out.

    A problem is added when there is no address. More than one way out is not one: the
    operator names the address to record, and is told what the others then miss.
    """
    targets = set(leaves.values())
    pairs = ", ".join(f"{subnet_id} through {target}" for subnet_id, target in leaves.items())
    if not all(target.startswith("nat-") for target in targets):
        if asked.egress_cidr is None:
            subnet_id, target = next(item for item in leaves.items() if not item[1].startswith("nat-"))
            problems.append(
                f"the private subnet {subnet_id} sends {DEFAULT_ROUTE} to {target}, which is not a NAT gateway: "
                "the public address its traffic arrives from cannot be read. Give it with --egress-cidr <address>/32"
            )
        return asked.egress_cidr, pairs if len(targets) > 1 else None
    if len(targets) > 1:
        if asked.egress_cidr is None:
            problems.append(
                f"the private subnets leave through different NAT gateways ({pairs}): this release records one "
                "address. Give the address the sign-in service's calls arrive from with --egress-cidr <address>/32, "
                "or name private subnets that share a NAT gateway"
            )
        return asked.egress_cidr, pairs
    (nat_id,) = targets
    rows = _json(
        aws, "ec2", "describe-nat-gateways", "--region", region, "--filter", f"Name=nat-gateway-id,Values={nat_id}"
    ).get("NatGateways", [])  # fmt: skip
    nat = next(iter(rows), None)
    name = f"the NAT gateway {nat_id}"
    if nat is None:
        problems.append(
            f"{name} is not in this account and region, though the private subnets send {DEFAULT_ROUTE} to it: "
            "point their default route at a NAT gateway that exists"
        )
        return None, None
    if nat.get("State") != "available":
        problems.append(f"{name} is {nat.get('State')}: the private subnets have no way out until it is available")
        return None, None
    addresses = [item["PublicIp"] for item in nat.get("NatGatewayAddresses") or [] if item.get("PublicIp")]
    if len(addresses) != 1:
        found = "no public address" if not addresses else f"{len(addresses)} public addresses"
        if asked.egress_cidr is None:
            problems.append(
                f"{name} has {found}: the one address the private subnets' traffic arrives from cannot be read. "
                "Give it with --egress-cidr <address>/32"
            )
        return asked.egress_cidr, f"{name} has {found}" if addresses else None
    read = f"{addresses[0]}/32"
    if asked.egress_cidr not in (None, read):
        problems.append(
            f"--egress-cidr is {asked.egress_cidr}, but the private subnets leave through {name}, whose address "
            f"is {read}: leave --egress-cidr out, or correct it"
        )
        return None, None
    return read, None


def values_of(asked: Asked, facts: dict[str, str], *, private_route_tables: str | None) -> dict[str, str]:
    """What every later step reads, under the names its readers use.

    The same names and shapes whether the VPC is the stack's or the operator's: after this,
    nothing asks who created it. ``private_route_tables`` is ``None`` for a VPC that was
    given, and the name is then absent: where these values are stored holds no empty value.
    """
    return {
        # The data service: coa/scripts/lib/cdk-context.sh turns these into the network stack's context.
        "SCL_VPC_ID": asked.vpc_id,
        "SCL_VPC_CIDR_BLOCK": facts["cidr"],
        "SCL_VPC_AZS": facts["zones"],
        "SCL_VPC_PUBLIC_SUBNET_IDS": facts["public"],
        "SCL_VPC_PRIVATE_SUBNET_IDS": facts["private"],
        **({} if private_route_tables is None else {"SCL_VPC_PRIVATE_ROUTE_TABLE_IDS": private_route_tables}),
        "SCL_EXECUTE_API_VPC_ENDPOINT_ID": asked.endpoint_id,
        # The console: the address its host and load balancer admit the sign-in service from,
        # and the prefix list its policy interceptor is let out to.
        "LPCOA_IDP_EGRESS_CIDR": facts["egress"],
        "LPCOA_S3_PREFIX_LIST_ID": facts["s3_prefix_list"],
    }


def render(values: dict[str, str], source: str) -> str:
    lines = [
        f"# The network of {source}, written by platform/network/network.py.",
        "# Do not edit and do not commit: rerun the command instead.",
    ]
    return "\n".join(lines + [f"{key}={value}" for key, value in values.items()]) + "\n"


def write_values(path: Path, text: str) -> str:
    """Write the file; refuse a path inside a repository, or a file that names another network."""
    path = path.resolve()
    if any((parent / ".git").exists() for parent in path.parents):
        raise Refused(
            f"{path} is inside a git repository. The file names the resources of one account, which do "
            "not belong in a commit: write it outside the source tree."
        )
    if path.exists():
        if path.read_text() == text:
            return "unchanged"
        raise Refused(
            f"{path} exists and names another network. An environment stays in the VPC and the subnets it was "
            "installed into: this is the file of another VPC, region or account, or of other subnets of this "
            "one. Nothing was written; when nothing has been installed from that file yet, remove it and run again."
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return "written"


# ---- the stack ------------------------------------------------------------------------------


def stack_parameters(stack: dict) -> dict[str, str]:
    return {item["ParameterKey"]: item["ParameterValue"] for item in stack.get("Parameters") or []}


def _list(text: str) -> tuple[str, ...]:
    return tuple(text.split(",")) if text else ()


def asked_of_stack(outputs: dict[str, str]) -> tuple[list[str], Asked | None]:
    """The stack's own VPC as its outputs name it; a problem for every output that has not the shape."""

    def ids(name: str, kind: str, counts: tuple[int, ...]) -> tuple[str, ...]:
        found = _list(outputs[name])
        good = len(found) in counts and len(set(found)) == len(found) and all(IDS[kind].fullmatch(i) for i in found)
        if not good:
            problems.append(f"the output {name} is {outputs[name]!r}, not {' or '.join(map(str, counts))} {kind} id(s)")
        return found

    problems: list[str] = []
    vpc = ids("VpcId", "vpc", (1,))
    public = ids("PublicSubnetIds", "subnet", (2,))
    private = ids("PrivateSubnetIds", "subnet", (2,))
    ids("PrivateRouteTableIds", "route table", (1, 2))
    endpoint = ids("ExecuteApiVpcEndpointId", "endpoint", (1,))
    zones = _list(outputs["AvailabilityZones"])
    if len(zones) != 2 or len(set(zones)) != 2:
        problems.append(f"the output AvailabilityZones is {outputs['AvailabilityZones']!r}, not two availability zones")
    egress = egress_problem(outputs["NatEgressCidr"])
    if egress:
        problems.append(f"the output NatEgressCidr {outputs['NatEgressCidr']!r} {egress}")
    if problems:
        return problems, None
    return [], Asked(vpc[0], public, private, endpoint[0], None)


def problems_of(aws: Aws, args: argparse.Namespace, env: str, stack: dict | None) -> tuple[list[str], dict[str, str]]:
    """Why the stack is not what the rest of the deployment may rely on (empty when it is), and its values."""
    if stack is None:
        return [f"the stack {args.stack_name} does not exist in {args.region}"], {}
    if stack["StackStatus"] not in READY:
        return [f"the stack is {stack['StackStatus']}, not complete"], {}
    problems: list[str] = []
    if stack_parameters(stack).get("EnvName") != env:
        return [
            f"the stack {args.stack_name} was created with EnvName {stack_parameters(stack).get('EnvName')!r}: "
            "its name and its environment disagree, so it is not relied on"
        ], {}
    if not stack.get("EnableTerminationProtection"):
        problems.append("termination protection is off (run `deploy` again to turn it on)")
    outputs = stack_outputs(stack)
    missing = [name for name in OUTPUTS if not outputs.get(name)]
    if missing:
        return problems + [f"the stack has no output {', '.join(missing)}: it is not from network.yaml"], {}
    shapes, asked = asked_of_stack(outputs)
    if asked is None:
        return problems + shapes, {}

    # The VPC itself is asked what a VPC of the operator's is asked, and what is read of it
    # must be what the stack reports: the outputs are what the later steps are handed.
    found, facts = examine(aws, args.region, args.account_id, asked)
    problems += found
    for name, fact, what in (
        ("VpcCidr", "cidr", "the range"),
        ("AvailabilityZones", "zones", "the availability zones"),
        ("PrivateSubnetIds", "private", "the private subnets"),
        ("PrivateRouteTableIds", "private_route_tables", "the private route tables"),
    ):
        if fact in facts and facts[fact] != outputs[name]:
            problems.append(f"the stack reports {what} {outputs[name]}, but the VPC has {facts[fact]}")
    if facts.get("egress") and facts["egress"] != outputs["NatEgressCidr"]:
        problems.append(
            f"the stack reports the egress address {outputs['NatEgressCidr']}, but the private subnets leave "
            f"from {facts['egress']}"
        )
    if problems:
        return problems, {}
    return [], values_of(asked, facts, private_route_tables=outputs["PrivateRouteTableIds"])


def _report(problems: list[str]) -> int:
    for problem in problems:
        print(f"network: {problem}", file=sys.stderr)
    return 1


# ---- commands -------------------------------------------------------------------------------


def require_same_range(args: argparse.Namespace, stack: dict) -> None:
    current = stack_parameters(stack).get("VpcCidr")
    if stack["StackStatus"] in READY and current != args.vpc_cidr:
        raise Refused(
            f"{args.stack_name} exists with the range {current}, not {args.vpc_cidr}. Everything installed into "
            "the VPC has an address in its range; this tool does not change it."
        )


def command_plan(aws: Aws, args: argparse.Namespace, env: str) -> int:
    stack = describe_stack(aws, args)
    if stack is None:
        print(
            f"{args.stack_name} does not exist in {args.region}: `deploy` would create it for the environment "
            f"{env} (one VPC {args.vpc_cidr}, two public and two private /24 subnets in two availability zones, "
            "one NAT gateway with one Elastic IP, the gateway endpoints for S3 and DynamoDB, and one interface endpoint, for "
            "the data service's private API)."
        )
        return 0
    require_same_range(args, stack)
    return command_verify(aws, args, env, stack)


def command_deploy(aws: Aws, args: argparse.Namespace, env: str) -> int:
    stack = describe_stack(aws, args)
    if stack is None:
        print(f"Creating {args.stack_name} in {args.region} ...")
        # Protection is turned on once the stack is complete: a failed creation rolls back and
        # leaves nothing, and the failed stack can be deleted.
        _json(
            aws, "cloudformation", "create-stack", "--stack-name", args.stack_name,
            "--region", args.region, "--template-body", f"file://{TEMPLATE}",
            "--parameters",
            f"ParameterKey=EnvName,ParameterValue={env}",
            f"ParameterKey=VpcCidr,ParameterValue={args.vpc_cidr}",
            "--tags", "Key=lpcoa:component,Value=network",
        )  # fmt: skip
        waited = aws(
            "cloudformation", "wait", "stack-create-complete",
            "--stack-name", args.stack_name, "--region", args.region,
        )  # fmt: skip
        stack = stack_after_wait(aws, args, waited, released="nothing it created is left")
    elif stack["StackStatus"] not in READY:
        raise Refused(f"{args.stack_name} is {stack['StackStatus']}; this tool only creates the stack")
    else:
        require_same_range(args, stack)
    if not stack.get("EnableTerminationProtection"):
        _json(
            aws, "cloudformation", "update-termination-protection", "--enable-termination-protection",
            "--stack-name", args.stack_name, "--region", args.region,
        )  # fmt: skip
        stack = describe_stack(aws, args)
    return command_verify(aws, args, env, stack)


def command_verify(aws: Aws, args: argparse.Namespace, env: str, stack: dict | None = None) -> int:
    stack = stack if stack is not None else describe_stack(aws, args)
    problems, values = problems_of(aws, args, env, stack)
    if problems:
        return _report(problems)
    print(f"{args.stack_name} ({args.region}): complete, termination protection on.")
    _show(values)
    return 0


def _show(values: dict[str, str]) -> None:
    print(f"  VPC:              {values['SCL_VPC_ID']}  {values['SCL_VPC_CIDR_BLOCK']}")
    print(f"  zones:            {values['SCL_VPC_AZS']}")
    print(f"  public subnets:   {values['SCL_VPC_PUBLIC_SUBNET_IDS']}")
    print(f"  private subnets:  {values['SCL_VPC_PRIVATE_SUBNET_IDS']}")
    print(f"  egress address:   {values['LPCOA_IDP_EGRESS_CIDR']}")
    print(f"  execute-api:      {values['SCL_EXECUTE_API_VPC_ENDPOINT_ID']}")


def command_vars(aws: Aws, args: argparse.Namespace, env: str) -> int:
    problems, values = problems_of(aws, args, env, describe_stack(aws, args))
    if problems:
        return _report(problems)
    result = write_values(args.output, render(values, f"{args.stack_name} ({args.region})"))
    print(f"{args.output}: {result}")
    return 0


def command_given(aws: Aws, args: argparse.Namespace, asked: Asked) -> int:
    problems, facts = examine(aws, args.region, args.account_id, asked)
    if problems:
        _report(problems)
        count = "requirement is" if len(problems) == 1 else "requirements are"
        print(
            f"network: {len(problems)} {count} not met by {asked.vpc_id}. Nothing was written, and nothing in "
            "the VPC was changed: this command only reads.",
            file=sys.stderr,
        )
        return 1
    # No route table is handed on: nothing writes a route into an operator's route tables.
    values = values_of(asked, facts, private_route_tables=None)
    print(f"{asked.vpc_id} ({args.region}): an environment can be installed into it. Nothing in it was changed.")
    _show(values)
    text = render(values, f"{asked.vpc_id} ({args.region}), a VPC that was given")
    print("".join(line + "\n" for line in text.splitlines() if not line.startswith("#")), end="")
    if facts.get("egress_note"):
        print(f"note: {facts['egress_note']}")
    if args.output is not None:
        print(f"{args.output}: {write_values(args.output, text)}")
    return 0


COMMANDS = {"plan": command_plan, "deploy": command_deploy, "verify": command_verify, "vars": command_vars}


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = top.add_subparsers(dest="command", required=True)
    for name in (*COMMANDS, "given"):
        sub = commands.add_parser(name)
        if name != "given":
            sub.add_argument("--stack-name", required=True, help="lpcoa-<environment>-vpc")
        sub.add_argument("--region", required=True)
        sub.add_argument("--account-id", required=True, help="the account the credentials must belong to")
        if name in ("plan", "deploy"):
            sub.add_argument("--vpc-cidr", required=True, help="the range of the VPC, /16 to /22 (10.1.0.0/16)")
        if name == "vars":
            sub.add_argument("--output", type=Path, required=True)
        if name == "given":
            sub.add_argument("--vpc-id", required=True, help="the VPC to install the environment into")
            sub.add_argument(
                "--public-subnet-ids", required=True,
                help="two, comma-separated; the load balancers and the console host go into the first",
            )  # fmt: skip
            sub.add_argument("--private-subnet-ids", required=True, help="two, comma-separated")
            sub.add_argument(
                "--execute-api-vpc-endpoint-id", required=True,
                help="the VPC's execute-api interface endpoint, with private DNS on",
            )  # fmt: skip
            sub.add_argument(
                "--egress-cidr", metavar="ADDRESS/32",
                help="the public address the private subnets reach the internet from; "
                "read from the NAT gateway when their default route goes to one",
            )  # fmt: skip
            sub.add_argument("--output", type=Path, help="write the values here when every requirement is met")
    return top


def main(argv: list[str] | None = None, aws: Aws = run_aws) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "given":
            asked = asked_of(args)
            require_region(args.region)
            require_account(aws, args)
            return command_given(aws, args, asked)
        env = environment_of(args.stack_name)
        # Before any AWS call: the environment `default` is the default deployment's (frozen), and nothing
        # of this repository is deployed outside the China partition.
        require_names(env, args.region)
        if "vpc_cidr" in args:
            require_vpc_cidr(args.vpc_cidr)
        require_account(aws, args)
        return COMMANDS[args.command](aws, args, env)
    except Refused as refusal:
        print(f"network: {refusal}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
