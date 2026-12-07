#!/usr/bin/env python3
"""Acceptance item 10 — security posture of the deployment. Read-only.

Checks, for the resources of one deployment (name prefix `<prefix>-`, VPC from SSM
`/<prefix>/<env>/network/vpc-id` or --vpc-id):
  a. every S3 bucket of the deployment has the four public-access blocks set
  b. OpenSearch domains are VPC-only; Neptune and RDS instances are not publicly accessible
     and their security groups admit no address outside the VPC
  c. the self-built public entry is the agreed port only: internet-facing load balancer
     listeners, security-group rules open to the world, public addresses in the VPC,
     REST API endpoint types, Lambda function URLs (where the region has that API; where it
     has not, that is established with a control call and recorded as its own check) and,
     always, the functions' resource policies: no statement for everyone without a narrowing
     condition, no `lambda:InvokeFunctionUrl`, no `lambda:FunctionUrlAuthType` condition
  d. optional, from this host: TCP probe of the entry address (--probe-host), only
     --entry-port may answer

Not checked here: CloudFront distributions and API Gateway HTTP APIs (v2) — the China
deployment creates neither; a distribution or an HTTP API added by hand would not be seen.
"Open to the world" means the exact ranges 0.0.0.0/0 and ::/0.

A read that fails (access denied, throttling) is an error of the item, never "nothing
found": every failed read is listed and fails the check "every read succeeded".

  python3 items/item10_security.py --profile <P> --region cn-northwest-1 --prefix PFX --env ENV \
      --entry-port 8443 [--probe-host <ENTRY_IP>] [--bucket-prefix PFX-]
"""

from __future__ import annotations

import ipaddress
import json
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from botocore.exceptions import ClientError, EndpointConnectionError  # noqa: E402

from lib import cmd  # noqa: E402
from lib.evidence import ACCEPTANCE_ITEMS, Item, Masker, refresh_summary  # noqa: E402
from lib.judge import (  # noqa: E402
    bucket_ok,
    function_urls,
    policy_status,
    reads_succeeded,
    resource_policies,
)

WORLD = {"0.0.0.0/0", "::/0"}
PROBE_PORTS = [22, 80, 443, 3389, 5432, 8080, 8081, 8182, 8443, 9000, 9200]


def world_rules(sg: dict) -> list[dict]:
    out = []
    for perm in sg.get("IpPermissions", []):
        cidrs = [r["CidrIp"] for r in perm.get("IpRanges", [])] + [r["CidrIpv6"] for r in perm.get("Ipv6Ranges", [])]
        for c in cidrs:
            if c in WORLD:
                out.append(
                    {
                        "group": sg["GroupId"],
                        "name": sg.get("GroupName"),
                        "protocol": perm.get("IpProtocol"),
                        "from": perm.get("FromPort"),
                        "to": perm.get("ToPort"),
                        "cidr": c,
                    }
                )
    return out


def outside_vpc_rules(sg: dict, vpc_cidrs: list) -> list[dict]:
    out = []
    for perm in sg.get("IpPermissions", []):
        for r in perm.get("IpRanges", []):
            net = ipaddress.ip_network(r["CidrIp"], strict=False)
            if not any(net.subnet_of(v) for v in vpc_cidrs):
                out.append(
                    {
                        "group": sg["GroupId"],
                        "from": perm.get("FromPort"),
                        "to": perm.get("ToPort"),
                        "cidr": r["CidrIp"],
                    }
                )
        for r in perm.get("Ipv6Ranges", []):
            out.append(
                {"group": sg["GroupId"], "from": perm.get("FromPort"), "to": perm.get("ToPort"), "cidr": r["CidrIpv6"]}
            )
    return out


def gather_function_urls(lam, functions: list[str], control_name: str) -> tuple[dict, list[dict]]:
    """Answers of ``ListFunctionUrlConfigs``: for ``control_name`` — a name that must not
    exist — and for every function, each as ``{"function", "code", "message", "urls"}``.

    The control tells a region without the function-URL API (the same refusal for
    everything) from a refusal that is about a function or about this caller; it is always
    a call of its own, never one of the deployment's functions standing in.
    """

    def url_configs(function: str) -> dict:
        try:
            configs = lam.list_function_url_configs(FunctionName=function).get("FunctionUrlConfigs", [])
            return {"function": function, "code": None, "message": None, "urls": configs}
        except ClientError as e:
            err = e.response["Error"]
            return {"function": function, "code": err["Code"], "message": err.get("Message", ""), "urls": []}

    if control_name in functions:
        raise ValueError(f"the control name {control_name} is a function of the deployment")
    return url_configs(control_name), [url_configs(f) for f in functions]


def gather_resource_policies(lam, functions: list[str]) -> tuple[list[dict], list[str]]:
    """Each function's own resource policy (``GetPolicy`` without a qualifier: policies on
    an alias or a version are not read). Returns ``(rows, read_errors)``; a row is
    ``{"function", "policy"}`` — None when the function has no resource policy — or
    ``{"function", "read_error"}`` when the read failed for any other reason."""
    rows, errors = [], []
    for f in functions:
        try:
            rows.append({"function": f, "policy": json.loads(lam.get_policy(FunctionName=f)["Policy"])})
        except ClientError as e:
            code = e.response["Error"]["Code"]
            if code == "ResourceNotFoundException":  # the function has no resource policy
                rows.append({"function": f, "policy": None})
            else:
                rows.append({"function": f, "read_error": code})
                errors.append(f"lambda:GetPolicy {f}: {code}")
    return rows, errors


def main(argv: list[str] | None = None) -> int:
    p = cmd.base_parser(__doc__.split("\n")[0])
    p.add_argument("--entry-port", type=int, default=8443)
    p.add_argument("--vpc-id")
    p.add_argument("--bucket-prefix", help="default: <prefix>-")
    p.add_argument("--probe-host", help="entry address to probe from this host (TCP connect only)")
    args = p.parse_args(argv)
    cfg = cmd.cfg_for(args, f"aws {args.region} {args.prefix}-{args.env}")
    s = cmd.session(args)
    name_prefix = f"{args.prefix}-"
    bucket_prefix = args.bucket_prefix or name_prefix
    with Item(cfg, 10, ACCEPTANCE_ITEMS[10], Masker([])) as it:
        read_errors: list[str] = []  # reads that failed: an unreadable resource is not a clean one
        ec2 = s.client("ec2")
        vpc_id = (
            args.vpc_id
            or s.client("ssm").get_parameter(Name=f"/{args.prefix}/{args.env}/network/vpc-id")["Parameter"]["Value"]
        )
        vpc = ec2.describe_vpcs(VpcIds=[vpc_id])["Vpcs"][0]
        vpc_cidrs = [ipaddress.ip_network(a["CidrBlock"]) for a in vpc.get("CidrBlockAssociationSet", [])]
        it.observe("vpc", {"id": vpc_id, "cidrs": [str(c) for c in vpc_cidrs]})

        # a. S3
        s3 = s.client("s3")
        rows = []
        for b in s3.list_buckets()["Buckets"]:
            if not b["Name"].startswith(bucket_prefix):
                continue
            try:
                loc = s3.get_bucket_location(Bucket=b["Name"]).get("LocationConstraint") or "us-east-1"
            except ClientError as e:
                # A bucket whose region cannot be read is not skipped: it may be one of ours.
                read_errors.append(f"s3:GetBucketLocation {b['Name']}: {e.response['Error']['Code']}")
                continue
            if loc != args.region:
                continue
            try:
                blk = s3.get_public_access_block(Bucket=b["Name"])["PublicAccessBlockConfiguration"]
            except ClientError as e:
                blk = {"error": e.response["Error"]["Code"]}  # no block configured, or unreadable: not ok below
            try:
                is_public, code = s3.get_bucket_policy_status(Bucket=b["Name"])["PolicyStatus"]["IsPublic"], None
            except ClientError as e:
                is_public, code = None, e.response["Error"]["Code"]
            public, policy_error = policy_status(is_public, code)
            if policy_error:
                read_errors.append(f"s3:GetBucketPolicyStatus {b['Name']}: {policy_error}")
            rows.append(
                {
                    "bucket": b["Name"],
                    "block": blk,
                    "policy_public": public,
                    "ok": bucket_ok(blk, public),
                }
            )
        it.save_json("s3-buckets.json", rows)
        it.check(
            "S3 buckets of the deployment found",
            bool(rows),
            f"{len(rows)} buckets named {bucket_prefix}* in {args.region}",
        )
        it.check(
            "S3: four public-access blocks true on every bucket, no public policy",
            all(r["ok"] for r in rows),
            [r["bucket"] for r in rows if not r["ok"]] or f"{len(rows)} buckets",
        )

        sgs = {
            g["GroupId"]: g
            for page in ec2.get_paginator("describe_security_groups").paginate(
                Filters=[{"Name": "vpc-id", "Values": [vpc_id]}]
            )
            for g in page["SecurityGroups"]
        }

        # b. OpenSearch (managed domains; serverless collections are reported for the reference deployment)
        os_rows = []
        try:
            osc = s.client("opensearch")
            names = [
                d["DomainName"]
                for d in osc.list_domain_names()["DomainNames"]
                if d["DomainName"].startswith(name_prefix)
            ]
            for i in range(0, len(names), 5):
                for d in osc.describe_domains(DomainNames=names[i : i + 5])["DomainStatusList"]:
                    vo = d.get("VPCOptions") or {}
                    bad = [
                        r for g in vo.get("SecurityGroupIds", []) for r in outside_vpc_rules(sgs.get(g, {}), vpc_cidrs)
                    ]
                    os_rows.append(
                        {
                            "domain": d["DomainName"],
                            "vpc": vo.get("VPCId"),
                            "public_endpoint": d.get("Endpoint"),
                            "vpc_endpoints": bool(d.get("Endpoints")),
                            "sg_rules_outside_vpc": bad,
                            "ok": bool(vo.get("VPCId")) and not d.get("Endpoint") and not bad,
                        }
                    )
        except (ClientError, EndpointConnectionError) as e:
            read_errors.append(f"opensearch:ListDomainNames/DescribeDomains: {type(e).__name__}: {str(e)[:200]}")
        it.save_json("opensearch.json", os_rows)
        if os_rows:
            it.check(
                "OpenSearch domains are VPC-only",
                all(r["ok"] for r in os_rows),
                [r for r in os_rows if not r["ok"]] or [r["domain"] for r in os_rows],
            )
        else:
            it.incomplete(f"no managed OpenSearch domain named {name_prefix}* (expected in the China deployment)")

        # b. Neptune + RDS (same API)
        rds = s.client("rds")
        db_rows = []
        for page in rds.get_paginator("describe_db_instances").paginate():
            for d in page["DBInstances"]:
                if d.get("DBSubnetGroup", {}).get("VpcId") != vpc_id:
                    continue
                bad = [
                    r
                    for g in d.get("VpcSecurityGroups", [])
                    for r in outside_vpc_rules(sgs.get(g["VpcSecurityGroupId"], {}), vpc_cidrs)
                ]
                db_rows.append(
                    {
                        "instance": d["DBInstanceIdentifier"],
                        "engine": d["Engine"],
                        "public": d.get("PubliclyAccessible"),
                        "sg_rules_outside_vpc": bad,
                        "ok": d.get("PubliclyAccessible") is False and not bad,
                    }
                )
        it.save_json("databases.json", db_rows)
        it.check(
            "database instances found in the VPC (Neptune and RDS), a Neptune instance among them",
            any(r["engine"] == "neptune" for r in db_rows),
            [f"{r['instance']} ({r['engine']})" for r in db_rows],
        )
        it.check(
            "database instances in the VPC (Neptune and RDS): not publicly accessible, no rule from outside the VPC",
            all(r["ok"] for r in db_rows),
            [r for r in db_rows if not r["ok"]] or f"{len(db_rows)} instances",
        )

        # c. public entry
        elb = s.client("elbv2")
        lb_rows = []
        for page in elb.get_paginator("describe_load_balancers").paginate():
            for lb in page["LoadBalancers"]:
                if lb.get("VpcId") != vpc_id:
                    continue
                ports = sorted(
                    x["Port"] for x in elb.describe_listeners(LoadBalancerArn=lb["LoadBalancerArn"])["Listeners"]
                )
                lb_rows.append(
                    {
                        "name": lb["LoadBalancerName"],
                        "scheme": lb["Scheme"],
                        "type": lb["Type"],
                        "listener_ports": ports,
                    }
                )
        it.save_json("load-balancers.json", lb_rows)
        facing = [r for r in lb_rows if r["scheme"] == "internet-facing"]
        wrong = [r for r in facing if r["listener_ports"] != [args.entry_port]]
        it.check("exactly one internet-facing load balancer", len(facing) == 1, facing)
        it.check(f"internet-facing listeners are port {args.entry_port} only", not wrong, wrong or facing)

        open_rules = [r for g in sgs.values() for r in world_rules(g)]
        it.save_json("world-open-rules.json", open_rules)
        bad_rules = [
            r
            for r in open_rules
            if not (r["protocol"] == "tcp" and r["from"] == args.entry_port and r["to"] == args.entry_port)
        ]
        it.check(
            f"security groups: nothing open to the world except tcp/{args.entry_port}",
            not bad_rules,
            bad_rules or f"{len(open_rules)} world-open rule(s), all on the entry port",
        )

        pub_eni = []
        for page in ec2.get_paginator("describe_network_interfaces").paginate(
            Filters=[{"Name": "vpc-id", "Values": [vpc_id]}]
        ):
            for n in page["NetworkInterfaces"]:
                if n.get("Association", {}).get("PublicIp"):
                    pub_eni.append(
                        {
                            "eni": n["NetworkInterfaceId"],
                            "type": n.get("InterfaceType"),
                            "description": n.get("Description"),
                            "groups": [g["GroupId"] for g in n.get("Groups", [])],
                        }
                    )
        it.save_json("public-network-interfaces.json", pub_eni)
        other = [n for n in pub_eni if n["type"] not in ("nat_gateway", "network_load_balancer")]
        it.check(
            "public addresses in the VPC belong to NAT gateways or the entry load balancer only",
            not other,
            other or pub_eni,
        )

        apis = []
        try:
            for page in s.client("apigateway").get_paginator("get_rest_apis").paginate():
                for a in page["items"]:
                    if a["name"].startswith(name_prefix):
                        apis.append({"name": a["name"], "types": a.get("endpointConfiguration", {}).get("types", [])})
        except ClientError as e:
            read_errors.append(f"apigateway:GetRestApis: {e.response['Error']['Code']}")
        it.save_json("rest-apis.json", apis)
        it.check("REST APIs are PRIVATE", bool(apis) and all(a["types"] == ["PRIVATE"] for a in apis), apis)

        lam = s.client("lambda")
        functions = [
            f["FunctionName"]
            for page in lam.get_paginator("list_functions").paginate()
            for f in page["Functions"]
            if f["FunctionName"].startswith(name_prefix)
        ]
        control, reads = gather_function_urls(lam, functions, f"{name_prefix}e2e-no-such-function-{args.run_id}")
        it.save_json("function-url-reads.json", {"control": control, "functions": reads})
        url_checks, url_errors = function_urls(control, reads)
        for name, ok, detail in url_checks:
            it.check(name, ok, detail)
        read_errors += url_errors

        # Whatever the URL API says, a function URL open to the world needs a resource-policy
        # statement; the policies are read for every function.
        policies, policy_errors = gather_resource_policies(lam, functions)
        read_errors += policy_errors
        it.save_json("function-resource-policies.json", policies)
        it.check(*resource_policies(policies))

        # d. probe from this host
        it.check(*reads_succeeded(read_errors))

        if args.probe_host:
            res = {}
            for port in sorted(set(PROBE_PORTS + [args.entry_port])):
                try:
                    with socket.create_connection((args.probe_host, port), timeout=4):
                        res[port] = "open"
                except TimeoutError:
                    res[port] = "filtered"
                except OSError as e:
                    res[port] = f"closed ({e.errno})"
            it.save_json("port-probe.json", res)
            opened = [p_ for p_, v in res.items() if v == "open"]
            it.check(f"probe from this host: only port {args.entry_port} answers", opened == [args.entry_port], res)
        else:
            it.incomplete("port probe of the entry address not run (--probe-host)")
    refresh_summary(cfg)  # the summary must not predate this result
    return 0 if it.status == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
