"""scripts/role_boundary.py: an environment's permissions boundary is put on the roles it
already has — the environment's own, by name or by tag; never over another boundary; never
on a role whose policies the boundary would cut, until that role is named. IAM is a stub."""
import json
import re
from types import SimpleNamespace

import pytest

from tests.consistency import iam_policy_eval as ev
from tests.test_cn_distribution import REPO, module

ACCOUNT = "123456789012"
ENV = "v9"
BOUNDARY = f"arn:aws-cn:iam::{ACCOUNT}:policy/launchpad-role-boundary-{ENV}"
BUCKET = f"launchpad-artifacts-{ACCOUNT}-cn-northwest-1-{ENV}"
INSIDE = {"Version": "2012-10-17", "Statement": [
    {"Sid": "SkillBundleObjects", "Effect": "Allow", "Action": ["s3:GetObject"],
     "Resource": [f"arn:aws-cn:s3:::{BUCKET}/skills/a/*"]}]}
OUTSIDE = {"Version": "2012-10-17", "Statement": [
    {"Sid": "OldModelAccess", "Effect": "Allow", "Action": "bedrock:InvokeModel",
     "Resource": "*"},
    {"Sid": "SkillBundleObjects", "Effect": "Allow", "Action": "s3:GetObject",
     "Resource": f"arn:aws-cn:s3:::{BUCKET}/skills/a/*"}]}


class NoSuchEntity(Exception):
    pass


class Iam:
    exceptions = SimpleNamespace(NoSuchEntityException=NoSuchEntity)

    def __init__(self, document):
        self.document = document
        self.roles: dict[str, dict] = {}
        self.calls: list[tuple] = []

    def role(self, name, *, boundary=None, policies=None, tags=None, attached=()):
        self.roles[name] = {"boundary": boundary, "policies": policies or {"caps": INSIDE},
                            "tags": tags or {}, "attached": list(attached)}

    def get_policy(self, PolicyArn):
        if self.document is None or PolicyArn != BOUNDARY:
            raise NoSuchEntity(PolicyArn)
        return {"Policy": {"DefaultVersionId": "v3"}}

    def get_policy_version(self, PolicyArn, VersionId):
        assert (PolicyArn, VersionId) == (BOUNDARY, "v3")
        return {"PolicyVersion": {"Document": self.document}}

    def get_paginator(self, name):
        assert name == "list_roles"
        names = sorted(self.roles)
        pages = [{"Roles": [{"RoleName": n} for n in names[i:i + 3]]}
                 for i in range(0, len(names), 3)]
        return SimpleNamespace(paginate=lambda: iter(pages))

    def list_role_tags(self, RoleName):
        return {"Tags": [{"Key": k, "Value": v} for k, v in self.roles[RoleName]["tags"].items()]}

    def get_role(self, RoleName):
        role = {"RoleName": RoleName}
        if self.roles[RoleName]["boundary"]:
            role["PermissionsBoundary"] = {
                "PermissionsBoundaryArn": self.roles[RoleName]["boundary"]}
        return {"Role": role}

    def list_role_policies(self, RoleName):
        return {"PolicyNames": sorted(self.roles[RoleName]["policies"])}

    def get_role_policy(self, RoleName, PolicyName):
        return {"PolicyDocument": self.roles[RoleName]["policies"][PolicyName]}

    def list_attached_role_policies(self, RoleName):
        return {"AttachedPolicies": [{"PolicyArn": a} for a in self.roles[RoleName]["attached"]]}

    def put_role_permissions_boundary(self, RoleName, PermissionsBoundary):
        self.calls.append(("put", RoleName, PermissionsBoundary))
        self.roles[RoleName]["boundary"] = PermissionsBoundary

    def delete_role_permissions_boundary(self, RoleName):
        self.calls.append(("delete", RoleName))
        self.roles[RoleName]["boundary"] = None


STS = SimpleNamespace(get_caller_identity=lambda: {
    "Account": ACCOUNT, "Arn": f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/Operator/me"})


def _boundary_document() -> dict:
    """The real one, rendered for this environment."""
    template = ev.load_template(REPO / "infra/ec2/launchpad-host-state.yaml")
    scope = ev.template_scope(template, region="cn-northwest-1", account=ACCOUNT,
                              partition="aws-cn", parameters={"EnvName": ENV})
    return {"Version": "2012-10-17", "Statement": ev.render(
        template["Resources"]["RoleBoundary"]["Properties"]["PolicyDocument"]["Statement"], scope)}


@pytest.fixture
def script():
    return module(REPO / "scripts/role_boundary.py")


@pytest.fixture
def iam():
    world = Iam(_boundary_document())
    world.role(f"launchpad-agent-support-0123abcd-{ENV}")
    world.role(f"launchpad-agent-execution-role-cn-northwest-1-{ENV}")
    world.role(f"launchpad-gateway-role-cn-northwest-1-{ENV}")
    world.role(f"launchpad-codebuild-role-cn-north-1-{ENV}")
    world.role(f"launchpad-policy-interceptor-{ENV}")
    world.role("launchpad-evalfn-aaaa", tags={"launchpad:env": ENV})
    # not this environment's, each for its own reason
    world.role("launchpad-evalfn-bbbb", tags={"launchpad:env": "zz"})
    world.role("launchpad-evalfn-cccc")
    world.role("launchpad-agent-support-0123abcd")            # a name without a suffix
    world.role("launchpad-agent-support-0123abcd-zz")
    world.role(f"launchpad-cn-ops-cn-northwest-1-{ENV}")      # the host's own role
    world.role(f"launchpad-memory-admin-cn-northwest-1-{ENV}")
    world.role(f"launchpad-memory-extractor-cn-northwest-1-{ENV}")
    world.role("otherproduct-x1-serve")
    return world


OURS = sorted([
    f"launchpad-agent-support-0123abcd-{ENV}",
    f"launchpad-agent-execution-role-cn-northwest-1-{ENV}",
    f"launchpad-gateway-role-cn-northwest-1-{ENV}",
    f"launchpad-codebuild-role-cn-north-1-{ENV}",
    f"launchpad-policy-interceptor-{ENV}",
    "launchpad-evalfn-aaaa",
])


def _run(script, iam, operation, *, accept=(), yes=False, env=ENV):
    args = script.argparse.Namespace(operation=operation, env=env,
                                     accept_outside=list(accept), yes=yes)
    return script.run(args, iam, STS)


def test_plan_names_this_environments_roles_and_changes_nothing(script, iam, capsys):
    assert _run(script, iam, "plan") == 0
    out = capsys.readouterr().out
    listed = sorted(re.findall(r"^unbounded\s+(\S+)$", out, re.M))
    assert listed == OURS
    assert "6 role(s) to bound, 0 already bounded, 0 with grants outside" in out
    assert iam.calls == []


def test_a_role_the_host_can_name_but_the_back_fill_does_not_know_is_listed_and_left_alone(
    script, iam, capsys,
):
    """The host's statements are IAM patterns; this script reads names
    strictly. A role between the two is the one an operator has to look at — it is said,
    with what it carries, and never changed: not by `apply`, not by `remove`, and
    --accept-outside does not take it."""
    portal = f"launchpad-gateway-role-consent-portal-{ENV}"   # a hyphen in the middle
    bounded = f"launchpad-gateway-role-it-desk-{ENV}"         # somebody gave it the boundary
    iam.role(portal)
    iam.role(bounded, boundary=BOUNDARY)
    assert any(script.fnmatch.fnmatchcase(portal, p.format(env=ENV)) for p in script.NAMED)
    assert _run(script, iam, "plan") == 0
    out = capsys.readouterr().out
    assert re.findall(r"^not-recognised\s+(\S+)$", out, re.M) == [
        "launchpad-evalfn-cccc", portal, bounded]
    assert f"{portal}\n    not a name this back end makes; no boundary. NOT changed" in out
    assert f"{bounded}\n    not a name this back end makes; this environment's boundary." in out
    assert "launchpad-evalfn-cccc\n    carries no launchpad:env tag; no boundary." in out
    # another environment's roles are not this plan's to talk about
    assert "launchpad-evalfn-bbbb" not in out and "0123abcd-zz" not in out
    assert sorted(re.findall(r"^unbounded\s+(\S+)$", out, re.M)) == OURS
    assert ("6 role(s) to bound, 0 already bounded, 0 with grants outside the boundary "
            "(apply needs --accept-outside <role> for each); 3 not recognised and left "
            "alone (listed above)") in out
    assert iam.calls == []

    assert _run(script, iam, "apply") == 0
    assert sorted(name for _op, name, _arn in iam.calls) == OURS
    assert iam.roles[portal]["boundary"] is None
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["not_recognised"] == [
        "launchpad-evalfn-cccc", portal, bounded]
    iam.calls.clear()
    assert _run(script, iam, "remove", yes=True) == 0
    assert bounded not in {name for _op, name, *_rest in iam.calls}
    assert iam.roles[bounded]["boundary"] == BOUNDARY
    with pytest.raises(script.Refused, match="names no role of this environment"):
        _run(script, iam, "apply", accept=[portal])


def test_apply_attaches_the_boundary_to_those_roles_only_and_reads_it_back(script, iam, capsys):
    assert _run(script, iam, "apply") == 0
    assert sorted(name for _op, name, _arn in iam.calls) == OURS
    assert {arn for _op, _name, arn in iam.calls} == {BOUNDARY}
    bounded = sorted(n for n, r in iam.roles.items() if r["boundary"])
    assert bounded == OURS
    assert '"attached": 6' in capsys.readouterr().out
    # a second run finds nothing to do
    iam.calls.clear()
    assert _run(script, iam, "apply") == 0
    assert iam.calls == []


def test_a_role_whose_grants_the_boundary_would_cut_is_not_bounded_until_it_is_named(
    script, iam, capsys,
):
    old = f"launchpad-agent-support-0123abcd-{ENV}"
    iam.roles[old]["policies"] = {"caps": OUTSIDE}
    managed = f"launchpad-gateway-role-cn-northwest-1-{ENV}"
    iam.roles[managed]["attached"] = ["arn:aws-cn:iam::aws:policy/ReadOnlyAccess"]
    assert _run(script, iam, "plan") == 0
    out = capsys.readouterr().out
    assert "outside the boundary: caps / OldModelAccess: bedrock:InvokeModel on *" in out
    assert "SkillBundleObjects" not in out  # what is covered is not listed
    assert "attached managed policy arn:aws-cn:iam::aws:policy/ReadOnlyAccess" in out
    assert "2 with grants outside the boundary" in out

    assert _run(script, iam, "apply") == 1
    assert iam.calls == []  # nothing at all, not even the roles that were fine
    err = capsys.readouterr().err
    assert old in err and managed in err

    assert _run(script, iam, "apply", accept=[old]) == 1
    assert iam.calls == []
    assert _run(script, iam, "apply", accept=[old, managed]) == 0
    assert sorted(name for _op, name, _arn in iam.calls) == OURS
    with pytest.raises(script.Refused, match="names no role of this environment"):
        _run(script, iam, "apply", accept=["otherproduct-x1-serve"])


def test_another_boundary_is_never_replaced_and_a_missing_policy_stops_everything(script, iam):
    iam.roles[f"launchpad-policy-interceptor-{ENV}"]["boundary"] = (
        f"arn:aws-cn:iam::{ACCOUNT}:policy/somebody-elses")
    for operation in ("plan", "apply", "remove"):
        with pytest.raises(script.Refused, match="ANOTHER permissions boundary"):
            _run(script, iam, operation, yes=True)
    assert iam.calls == []
    iam.document = None
    with pytest.raises(script.Refused, match="--stack state --current-template"):
        _run(script, iam, "plan")


def test_remove_is_the_way_back_and_needs_to_be_said(script, iam):
    assert _run(script, iam, "apply") == 0
    iam.calls.clear()
    with pytest.raises(script.Refused, match="pass --yes"):
        _run(script, iam, "remove")
    assert iam.calls == []
    assert _run(script, iam, "remove", yes=True) == 0
    assert sorted(name for _op, name in iam.calls) == OURS
    assert not any(r["boundary"] for r in iam.roles.values())


@pytest.mark.parametrize("env", ["", "kb", "V3", "toolong", "a-b"])
def test_a_frozen_or_malformed_environment_is_refused_before_any_call(script, iam, env):
    with pytest.raises(ValueError):
        _run(script, iam, "plan", env=env)
    assert iam.calls == []


def test_the_names_are_the_ones_the_hosts_role_may_write(script):
    """One list in three places: the host template's Iam* statements, this script, and
    `infra/tests/test_host_role_escalation.py`. A name added to the template and not here
    would leave that kind of role without the boundary after a back-fill."""
    template = ev.load_template()
    [statement] = [
        s for s in template["Resources"]["HostRoleMakesRoles"]["Properties"]
        ["PolicyDocument"]["Statement"] if s.get("Sid") == "IamWriteBoundedRolePolicies"]
    names = [r["Fn::Sub"].rsplit(":role/", 1)[1] for r in statement["Resource"]]
    assert names == [n.replace("{env}", "${EnvName}") for n in script.NAMED] + [script.TAGGED]


def test_the_help_names_the_roles_by_what_they_lack(script, capsys):
    """`--help` says which roles the script is for by the fact it reads: a role of the
    environment that has no permissions boundary."""
    with pytest.raises(SystemExit) as exited:
        script.main(["--help"])
    assert exited.value.code == 0
    said = " ".join(capsys.readouterr().out.split())
    assert ("The host's own role (infra/ec2/launchpad-cn-ec2.yaml) creates a role, and writes "
            "a policy into one, only while the environment's boundary "
            "(`launchpad-role-boundary-<env>`, the host state stack's) is attached to it. "
            "A role without it is one the host cannot update or delete the policies of. This "
            "script attaches the boundary to the environment's roles that have none.") in said
    assert ("run it only while the host's role is on a template that does not ask for the "
            "boundary, or the host cannot write those roles.") in said
    assert ("--accept-outside does not take it. The host can tag such a role and pass it to "
            "a service, and can write or delete it only if somebody gave it this "
            "environment's boundary by hand.") in said
