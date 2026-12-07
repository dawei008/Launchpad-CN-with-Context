#!/usr/bin/env python3
"""Put an environment's permissions boundary on the roles it already has.

    role_boundary.py plan   --env v3 [--profile P] [--region R]
    role_boundary.py apply  --env v3 [--accept-outside <role-name> ...]
    role_boundary.py remove --env v3 --yes          # the way back

The host's own role (infra/ec2/launchpad-cn-ec2.yaml) creates a role, and writes a policy
into one, only while the environment's boundary (`launchpad-role-boundary-<env>`, the host
state stack's) is attached to it. A role without it is one the host cannot update or
delete the policies of. This script attaches the boundary to the environment's roles that
have none. It is run ONCE per environment, by an operator with IAM administration
credentials — the host cannot do it, on purpose: it is denied
`iam:PutRolePermissionsBoundary` on every role.

Which roles — the names the host's role may write, and no other:

    launchpad-agent-*-<env>            an Agent's execution role, a workspace's / the hub's
    launchpad-gateway-role-*-<env>     a gateway's role
    launchpad-codebuild-role-*-<env>   a workspace's build role
    launchpad-policy-interceptor-<env> the policy interceptor's role
    launchpad-evalfn-*                 a code evaluator's role — its name carries no
                                       environment, so only one tagged launchpad:env=<env>

What `plan` shows for each: whether it already has the boundary, and every statement of
its policies that the boundary does NOT cover. Such a grant stops working the moment the
boundary is attached; `apply` therefore attaches nothing to a role that has one until the
role is named with --accept-outside (after reading what it is), and never replaces a
boundary a role already has. A role with an attached managed policy is listed as not
checked and needs the same naming. `remove` takes this environment's boundary off again —
from the roles that have exactly it — and is the rollback of `apply`; run it only while
the host's role is on a template that does not ask for the boundary, or the host cannot
write those roles.

A role the host's role can name but this script does not know is LISTED and left alone:
the host's statements are IAM patterns (`launchpad-gateway-role-*-<env>`), this script
reads names strictly, and between the two is exactly the role an operator has to look at —
a consent portal's role somebody named that way, a gateway of a scenario with a hyphen in
its name, a `launchpad-evalfn-*` role without the environment tag. `plan` and `apply` print
each as `not-recognised` with its boundary, if any; neither changes it, and
--accept-outside does not take it. The host can tag such a role and pass it to a service,
and can write or delete it only if somebody gave it this environment's boundary by hand.

Nothing here creates, deletes or rewrites a role or a policy.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from scripts import env_guard  # noqa: E402

ENV_TAG = "launchpad:env"
BOUNDARY_BASE = "launchpad-role-boundary"
#: the names of infra/ec2/launchpad-cn-ec2.yaml's Iam* statements (`{env}` = the environment);
#: backend/tests/test_role_boundary_script.py compares the two
NAMED = (
    "launchpad-agent-*-{env}",
    "launchpad-gateway-role-*-{env}",
    "launchpad-codebuild-role-*-{env}",
    "launchpad-policy-interceptor-{env}",
)
TAGGED = "launchpad-evalfn-*"
#: A second, stricter reading of the same names. The patterns above are IAM's and a `*`
#: matches anything — `launchpad-gateway-role-*-1` matches `launchpad-gateway-role-cn-
#: northwest-1`, a role of NO environment, whenever an environment could be called `1`.
#: env_guard refuses such a name; this does not rely on it: what stands before the
#: environment must be a whole name of its own, never the head of a region.
_REGION = r"[a-z]{{2}}(?:-[a-z]+)+-[0-9]"   # doubled braces: `.format(env=…)` below
STRICT = (
    r"launchpad-agent-execution-role-" + _REGION + r"-{env}",
    r"launchpad-agent-.+-[0-9a-f]{{8}}-{env}",           # <agent name>-<id8>-<env>
    r"launchpad-gateway-role-(?:" + _REGION + r"|[a-z0-9]+)-{env}",   # a region, or a scenario
    r"launchpad-codebuild-role-" + _REGION + r"-{env}",
    r"launchpad-policy-interceptor-{env}",
)


class Refused(Exception):  # noqa: N818
    """Nothing was changed."""


def _as_list(value) -> list:
    return [] if value is None else value if isinstance(value, list) else [value]


def inside(pattern: str, outer: str, *, fold: bool = False) -> bool:
    """Every string `pattern` matches is matched by `outer` (IAM wildcards): a `*` of the
    inner pattern may only be absorbed by a `*` of the outer one."""
    if fold:
        pattern, outer = pattern.lower(), outer.lower()
    regex = "".join(".*" if c == "*" else "[^*]" if c == "?" else re.escape(c) for c in outer)
    return re.fullmatch(regex, pattern, re.S) is not None


def outside(document: dict, boundary: dict) -> list[str]:
    """What an identity policy grants that the boundary does not cover, as text."""
    allowed = [(a, r) for s in _as_list(boundary.get("Statement"))
               if s.get("Effect") == "Allow"
               for a in _as_list(s.get("Action")) for r in _as_list(s.get("Resource"))]
    found = []
    for statement in _as_list(document.get("Statement")):
        if statement.get("Effect") != "Allow":
            continue
        sid = statement.get("Sid") or "(no Sid)"
        if "NotAction" in statement or "NotResource" in statement:
            found.append(f"{sid}: uses NotAction / NotResource — read it by hand")
            continue
        for action in _as_list(statement.get("Action")):
            for resource in _as_list(statement.get("Resource")):
                if not any(inside(action, a, fold=True) and inside(resource, r)
                           for a, r in allowed):
                    found.append(f"{sid}: {action} on {resource}")
    return found


def boundary_arn(sts, env: str) -> str:
    identity = sts.get_caller_identity()
    partition = identity["Arn"].split(":")[1]
    return f"arn:{partition}:iam::{identity['Account']}:policy/{BOUNDARY_BASE}-{env}"


def boundary_document(iam, arn: str) -> dict:
    try:
        policy = iam.get_policy(PolicyArn=arn)["Policy"]
    except iam.exceptions.NoSuchEntityException:
        raise Refused(
            f"{arn.rsplit('/', 1)[-1]} does not exist: the environment's state stack has no "
            "permissions boundary yet. Add it first — scripts/host_stack_update.py apply "
            "--stack state --current-template (docs/cn/interfaces/deploy.md §14)"
        ) from None
    version = iam.get_policy_version(PolicyArn=arn, VersionId=policy["DefaultVersionId"])
    return version["PolicyVersion"]["Document"]


def _tags(iam, name: str) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in iam.list_role_tags(RoleName=name).get("Tags", [])}


def is_environment_role(name: str, env: str) -> bool:
    """`name` is one of this environment's role names in full — not merely a string that
    ends the way `-<env>` does."""
    return any(re.fullmatch(p.format(env=re.escape(env)), name) for p in STRICT)


def environment_roles(iam, env: str) -> tuple[list[str], list[tuple[str, str]]]:
    """The roles of this environment the host's role may write — by name, and for the
    names that carry no environment by the tag their creation wrote — and, apart, the
    roles the host's patterns match that are NOT such a name: (role, why), never changed."""
    names, unrecognised = [], []
    for page in iam.get_paginator("list_roles").paginate():
        for role in page["Roles"]:
            name = role["RoleName"]
            if any(fnmatch.fnmatchcase(name, p.format(env=env)) for p in NAMED):
                if is_environment_role(name, env):
                    names.append(name)
                else:
                    unrecognised.append((name, "not a name this back end makes"))
            elif fnmatch.fnmatchcase(name, TAGGED):
                tagged = _tags(iam, name).get(ENV_TAG)
                if tagged == env:
                    names.append(name)
                elif tagged is None:
                    unrecognised.append((name, f"carries no {ENV_TAG} tag"))
    return sorted(names), sorted(unrecognised)


def report_unrecognised(iam, unrecognised: list[tuple[str, str]], arn: str) -> None:
    """Say which roles were seen and left alone — one read each, nothing written."""
    for name, why in unrecognised:
        role = iam.get_role(RoleName=name)["Role"]
        current = (role.get("PermissionsBoundary") or {}).get("PermissionsBoundaryArn")
        carries = ("this environment's boundary" if current == arn
                   else f"another boundary ({current.rsplit('/', 1)[-1]})" if current
                   else "no boundary")
        print(f"{'not-recognised':<15} {name}")
        print(f"    {why}; {carries}. NOT changed here, and not counted below. The host's "
              "role matches it by pattern: it can tag it and pass it to a service, and "
              "writes or deletes it only under this environment's boundary — decide by hand")


def inspect(iam, name: str, arn: str, boundary: dict) -> dict:
    role = iam.get_role(RoleName=name)["Role"]
    current = (role.get("PermissionsBoundary") or {}).get("PermissionsBoundaryArn")
    uncovered: list[str] = []
    for policy in iam.list_role_policies(RoleName=name).get("PolicyNames", []):
        document = iam.get_role_policy(RoleName=name, PolicyName=policy)["PolicyDocument"]
        uncovered += [f"{policy} / {line}" for line in outside(document, boundary)]
    attached = [p["PolicyArn"] for p in
                iam.list_attached_role_policies(RoleName=name).get("AttachedPolicies", [])]
    uncovered += [f"attached managed policy {a} — not checked, read it by hand"
                  for a in attached]
    state = "bounded" if current == arn else "other-boundary" if current else "unbounded"
    return {"role": name, "state": state, "boundary": current, "outside": uncovered}


def run(args: argparse.Namespace, iam, sts) -> int:
    env = env_guard.require_env_name(args.env, source="--env")
    arn = boundary_arn(sts, env)
    boundary = boundary_document(iam, arn)
    names, unrecognised = environment_roles(iam, env)
    rows = [inspect(iam, name, arn, boundary) for name in names]
    for row in rows:
        print(f"{row['state']:<15} {row['role']}")
        for line in row["outside"]:
            print(f"    outside the boundary: {line}")
    report_unrecognised(iam, unrecognised, arn)
    known = {row["role"] for row in rows}
    stray = sorted(set(args.accept_outside) - known)
    if stray:
        raise Refused(f"--accept-outside names no role of this environment: {', '.join(stray)}")
    foreign = [row["role"] for row in rows if row["state"] == "other-boundary"]
    if foreign:
        raise Refused(
            f"{', '.join(foreign)} already carry ANOTHER permissions boundary; it is never "
            "replaced here. Find out who set it before anything else"
        )
    if args.operation == "remove":
        if not args.yes:
            raise Refused("remove takes this environment's boundary off its roles: pass --yes")
        for row in rows:
            if row["state"] == "bounded":
                iam.delete_role_permissions_boundary(RoleName=row["role"])
                print(f"removed         {row['role']}")
        return 0
    todo = [row for row in rows if row["state"] == "unbounded"]
    blocked = [row["role"] for row in todo
               if row["outside"] and row["role"] not in args.accept_outside]
    if args.operation == "plan":
        print(f"{len(todo)} role(s) to bound, {len(rows) - len(todo)} already bounded, "
              f"{len(blocked)} with grants outside the boundary (apply needs "
              "--accept-outside <role> for each)"
              + (f"; {len(unrecognised)} not recognised and left alone (listed above)"
                 if unrecognised else ""))
        return 0
    if blocked:
        print("REFUSED: these roles hold grants the boundary would cut; nothing was attached. "
              "Read them above, then name each with --accept-outside: " + ", ".join(blocked),
              file=sys.stderr)
        return 1
    for row in todo:
        iam.put_role_permissions_boundary(RoleName=row["role"], PermissionsBoundary=arn)
        after = iam.get_role(RoleName=row["role"])["Role"].get("PermissionsBoundary") or {}
        if after.get("PermissionsBoundaryArn") != arn:
            raise RuntimeError(f"{row['role']} does not report the boundary after attaching it")
        print(f"attached        {row['role']}")
    print(json.dumps({"boundary": arn.rsplit("/", 1)[-1], "attached": len(todo),
                      "already": len(rows) - len(todo),
                      "not_recognised": [name for name, _why in unrecognised]}))
    return 0


def main(argv: list[str] | None = None) -> int:
    import boto3

    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("operation", choices=("plan", "apply", "remove"))
    parser.add_argument("--env", required=True)
    parser.add_argument("--profile")
    parser.add_argument("--region")
    parser.add_argument("--accept-outside", action="append", default=[], metavar="ROLE")
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args(argv)
    try:
        session = boto3.Session(profile_name=args.profile, region_name=args.region)
        return run(args, session.client("iam"), session.client("sts"))
    except (Refused, ValueError) as refusal:
        print(f"role boundary refused: {refusal}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
