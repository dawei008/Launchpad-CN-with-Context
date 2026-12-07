"""The back-fill of the host role's boundary for an environment named with digits only:
the name is refused, and the back-fill reads a role's
name strictly — the second test below takes the refusal away to show the latter. IAM is
the stub of `test_role_boundary_script.py`."""

from tests.consistency import iam_policy_eval as ev
from tests.test_cn_distribution import REPO, module
from tests.test_role_boundary_script import ACCOUNT, STS, Iam

ENV = "1"
BOUNDARY = f"arn:aws-cn:iam::{ACCOUNT}:policy/launchpad-role-boundary-{ENV}"


class IamOfEnvironmentOne(Iam):
    def get_policy(self, PolicyArn):  # noqa: N803
        assert PolicyArn == BOUNDARY
        return {"Policy": {"DefaultVersionId": "v1"}}

    def get_policy_version(self, PolicyArn, VersionId):  # noqa: N803
        return {"PolicyVersion": {"Document": self.document}}


def _document() -> dict:
    template = ev.load_template(REPO / "infra/ec2/launchpad-host-state.yaml")
    scope = ev.template_scope(template, region="cn-northwest-1", account=ACCOUNT,
                              partition="aws-cn", parameters={"EnvName": ENV})
    return {"Version": "2012-10-17", "Statement": ev.render(
        template["Resources"]["RoleBoundary"]["Properties"]["PolicyDocument"]["Statement"], scope)}


def _reads(bucket: str) -> dict:
    return {"caps": {"Version": "2012-10-17", "Statement": [
        {"Sid": "SkillBundleObjects", "Effect": "Allow", "Action": ["s3:GetObject"],
         "Resource": [f"arn:aws-cn:s3:::{bucket}/skills/a/*"]}]}}


def test_the_back_fill_of_a_digit_only_environment_leaves_unsuffixed_roles_alone():
    """`launchpad-gateway-role-*-1` matches `launchpad-gateway-role-cn-northwest-1`, a name
    with NO environment suffix, and that role's grants on the unsuffixed artifacts bucket
    (`launchpad-artifacts-<account>-cn-northwest-1`) are INSIDE environment 1's boundary
    for the same reason — so `plan` lists nothing as cut and `apply --env 1` attaches
    environment 1's boundary to roles this environment does not own, without being asked
    to name them. Either the name is refused, or only the role ending in `-1` after an
    environment-shaped name is touched."""
    script = module(REPO / "scripts/role_boundary.py")
    world = IamOfEnvironmentOne(_document())
    own = "launchpad-agent-support-0123abcd-1"
    world.role(own, policies=_reads(f"launchpad-artifacts-{ACCOUNT}-cn-northwest-1-1"))
    for name in ("launchpad-gateway-role-cn-northwest-1",
                 "launchpad-agent-execution-role-cn-northwest-1",
                 "launchpad-codebuild-role-cn-north-1"):
        world.role(name, policies=_reads(f"launchpad-artifacts-{ACCOUNT}-cn-northwest-1"))
    args = script.argparse.Namespace(operation="apply", env=ENV, accept_outside=[], yes=False)
    try:
        assert script.run(args, world, STS) == 0
    except ValueError:
        return  # the name is refused before anything is read: nothing was attached
    assert [call[1] for call in world.calls] == [own], world.calls


def test_the_back_fill_reads_names_strictly_even_if_such_a_name_were_accepted(monkeypatch):
    """The refusal of a digits-only name is one line in `env_guard`. Without it the
    back-fill still touches only a role whose name is one of this environment's IN FULL:
    what stands before `-1` must be a whole name (an agent's id, a region), and
    `…-cn-northwest-1` is a region with nothing after it."""
    script = module(REPO / "scripts/role_boundary.py")
    monkeypatch.setattr(script.env_guard, "require_env_name", lambda value, source: str(value))
    world = IamOfEnvironmentOne(_document())
    own = ["launchpad-agent-support-0123abcd-1", "launchpad-gateway-role-cn-northwest-1-1",
           "launchpad-agent-execution-role-cn-north-1-1", "launchpad-policy-interceptor-1"]
    for name in own:
        world.role(name, policies=_reads(f"launchpad-artifacts-{ACCOUNT}-cn-northwest-1-1"))
    for name in ("launchpad-gateway-role-cn-northwest-1",
                 "launchpad-agent-execution-role-cn-northwest-1",
                 "launchpad-codebuild-role-cn-north-1",
                 "launchpad-agent-support-0123abcd"):
        world.role(name, policies=_reads(f"launchpad-artifacts-{ACCOUNT}-cn-northwest-1"))
        assert not script.is_environment_role(name, "1"), name
    args = script.argparse.Namespace(operation="apply", env=ENV, accept_outside=[], yes=False)
    assert script.run(args, world, STS) == 0
    assert sorted(call[1] for call in world.calls) == sorted(own)


# ---------------------------------------------------------------------------
# A role the host can pass but the back-fill does not know
# ---------------------------------------------------------------------------


def test_plan_names_a_role_the_host_can_pass_but_the_back_fill_does_not_know(capsys):
    """The host's role names roles by IAM patterns (`launchpad-gateway-role-*-<env>`); the
    back-fill reads names strictly. A role between the two — an operator's
    consent-portal role, a workshop scenario with a hyphen in it — carries no boundary and
    is still one the host may tag and pass (IAM has no boundary condition on those two).
    That is exactly the role an operator has to look at, so `plan` lists it as not
    recognised."""
    from tests.test_role_boundary_script import ENV as OWN_ENV
    from tests.test_role_boundary_script import _boundary_document

    script = module(REPO / "scripts/role_boundary.py")
    world = Iam(_boundary_document())
    known = f"launchpad-agent-support-0123abcd-{OWN_ENV}"
    between = f"launchpad-gateway-role-consent-portal-{OWN_ENV}"
    world.role(known)
    world.role(between)
    assert any(script.fnmatch.fnmatchcase(between, p.format(env=OWN_ENV)) for p in script.NAMED)
    assert not script.is_environment_role(between, OWN_ENV)
    args = script.argparse.Namespace(operation="plan", env=OWN_ENV, accept_outside=[], yes=False)
    assert script.run(args, world, STS) == 0
    out = capsys.readouterr().out
    assert known in out
    assert between in out
