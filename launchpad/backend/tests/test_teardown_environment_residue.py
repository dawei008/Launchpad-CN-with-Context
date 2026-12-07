"""scripts/teardown.py — what an environment creates outside its stacks, and only its own.

Steps 2.3, 2.7 and 2.8 and the host stack's retained key: the members' Connections
(`lpconn-<env>-*`), the policy interceptor (function, role, log group, and the wait for its
network interfaces before the host stack), the code-evaluator functions with their roles
and log groups (`launchpad-evalfn-*`, told apart by tags because the name carries no
environment), and the KMS key the host template keeps on purpose.

Several environments can share an account, one of them without a suffix, so every test
here puts the other environments' look-alikes next to this one's and checks that they are
neither listed nor read nor deleted — and that nothing at all is listed without an
environment name. The script talks to AWS through boto3 clients, not the command line; the
clients here are stubs. No AWS.
"""

from __future__ import annotations

import pytest

from app.core import naming
from app.core.model_credential_names import ForeignCredentialError
from tests.test_teardown_script import StubCloudFormation, StubControl, StubIam, teardown

REGION = "cn-northwest-1"
ACCOUNT = "111122223333"
VAULT = f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:token-vault/default"
MANAGED = {"launchpad:managed": "true"}
OWN = {**MANAGED, "launchpad:env": "t1"}

INTERCEPTOR = "launchpad-policy-interceptor-t1"
INTERCEPTOR_GROUP = f"/aws/lambda/{INTERCEPTOR}"
# the same resource without a suffix, another environment's, a longer name and an
# unsuffixed function of another kind
FOREIGN_INTERCEPTORS = ["launchpad-policy-interceptor", "launchpad-policy-interceptor-p9",
                        "launchpad-policy-interceptor-t1x", "launchpad-audit-interceptor"]
NETWORK = "sg-0aa|subnet-0a,subnet-0b"
VPC = {"SecurityGroupIds": ["sg-0aa"], "SubnetIds": ["subnet-0b", "subnet-0a"], "VpcId": "vpc-1"}

OWN_EVALFN = "launchpad-evalfn-op-own"
ORPHAN_EVALFN_ROLE = "launchpad-evalfn-op-half"  # its function was never created
# name -> tags of everything that is NOT this environment's code evaluator
FOREIGN_EVALFNS = {
    "launchpad-evalfn-op-bare": dict(MANAGED),                        # no environment tag
    "launchpad-evalfn-op-p9": {**MANAGED, "launchpad:env": "p9"},        # another environment
    "launchpad-evalfn-op-n1": {**MANAGED, "launchpad:env": "n1"},
    "launchpad-evalfn-op-byhand": {"launchpad:env": "t1"},               # not ours: unmanaged
    "launchpad-evalfn-": dict(OWN),                                      # the bare prefix
    "team-evalfn-op": dict(OWN),                                         # not the name shape
}


class _NotFound(Exception):
    """Named like the service errors, which is how the script recognises "does not exist"."""


class ResourceNotFoundException(_NotFound):  # noqa: N818 — the service's name
    pass


class NoSuchEntityException(_NotFound):  # noqa: N818
    pass


class StubLambda:
    def __init__(self, functions: dict[str, dict] | None = None) -> None:
        # name -> {"tags": {...}, "vpc": {...} | None}
        self.functions = {n: dict(f) for n, f in (functions or {}).items()}
        self.reads: list[str] = []
        self.tag_reads: list[str] = []
        self.deleted: list[str] = []

    @staticmethod
    def arn(name: str) -> str:
        return f"arn:aws-cn:lambda:{REGION}:{ACCOUNT}:function:{name}"

    def get_function(self, FunctionName):  # noqa: N803
        self.reads.append(FunctionName)
        if FunctionName not in self.functions:
            raise ResourceNotFoundException(FunctionName)
        fn = self.functions[FunctionName]
        config = {"FunctionName": FunctionName, "FunctionArn": self.arn(FunctionName)}
        if fn.get("vpc"):
            config["VpcConfig"] = dict(fn["vpc"])
        return {"Configuration": config, "Tags": dict(fn.get("tags") or {})}

    def get_paginator(self, op):
        assert op == "list_functions"
        names = sorted(self.functions)
        pages = [{"Functions": [{"FunctionName": n, "FunctionArn": self.arn(n)} for n in chunk]}
                 for chunk in (names[:2], names[2:]) if chunk] or [{"Functions": []}]

        class _Pages:
            @staticmethod
            def paginate(**_kwargs):
                return iter(pages)

        return _Pages()

    def list_tags(self, Resource):  # noqa: N803
        name = Resource.rsplit(":", 1)[1]
        self.tag_reads.append(name)
        return {"Tags": dict(self.functions[name].get("tags") or {})}

    def delete_function(self, FunctionName):  # noqa: N803
        self.deleted.append(FunctionName)
        del self.functions[FunctionName]
        return {}


class Iam(StubIam):
    """`StubIam`, with the service's answer for a role that does not exist."""

    def list_role_tags(self, RoleName):  # noqa: N803
        if RoleName not in self.roles:
            raise NoSuchEntityException(RoleName)
        return super().list_role_tags(RoleName)


class StubLogs:
    """Log groups with tags, listed two per page."""

    class exceptions:  # noqa: N801 — boto3's attribute name
        ResourceNotFoundException = ResourceNotFoundException

    def __init__(self, groups: dict[str, dict] | None = None) -> None:
        self.groups = {n: dict(t) for n, t in (groups or {}).items()}  # name -> tags
        self.tag_reads: list[str] = []
        self.deleted: list[str] = []

    @staticmethod
    def arn(name: str) -> str:
        return f"arn:aws-cn:logs:{REGION}:{ACCOUNT}:log-group:{name}"

    def describe_log_groups(self, logGroupNamePrefix, limit=50, nextToken=None):  # noqa: N803
        names = sorted(n for n in self.groups if n.startswith(logGroupNamePrefix))
        start = int(nextToken or 0)
        out: dict = {"logGroups": [{"logGroupName": n, "arn": self.arn(n) + ":*"}
                                   for n in names[start:start + 2]]}
        if start + 2 < len(names):
            out["nextToken"] = str(start + 2)
        return out

    def list_tags_for_resource(self, resourceArn):  # noqa: N803
        assert not resourceArn.endswith(":*")
        name = resourceArn.split(":log-group:", 1)[1]
        self.tag_reads.append(name)
        return {"tags": dict(self.groups[name])}

    def delete_log_group(self, logGroupName):  # noqa: N803
        if logGroupName not in self.groups:
            raise ResourceNotFoundException(logGroupName)
        del self.groups[logGroupName]
        self.deleted.append(logGroupName)


def _eni(identifier: str, status: str = "in-use",
         function: str = "launchpad-policy-interceptor-t1") -> dict:
    """A network interface as Lambda makes one for a VPC function."""
    return {"NetworkInterfaceId": identifier, "Status": status, "InterfaceType": "lambda",
            "Description": f"AWS Lambda VPC ENI-{function}-00000000-1111-4222-8333-444444444444"}


class StubEc2:
    """Network interfaces over successive reads: an id is one Lambda still holds (`in-use`),
    a dict is the row itself. A deleted interface is gone from every later read."""

    def __init__(self, reads: list[list]) -> None:
        self.reads = [[_eni(i) if isinstance(i, str) else i for i in read] for read in reads]
        self.filters: list[list[dict]] = []
        self.deleted: list[str] = []

    def describe_network_interfaces(self, Filters, NextToken=None):  # noqa: N803
        self.filters.append(Filters)
        left = self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
        return {"NetworkInterfaces": [i for i in left
                                      if i["NetworkInterfaceId"] not in self.deleted]}

    def delete_network_interface(self, NetworkInterfaceId):  # noqa: N803
        self.deleted.append(NetworkInterfaceId)
        return {}


class StubKms:
    """Only `describe_key`: there is no way to delete or schedule anything through it."""

    def __init__(self, aliases: dict[str, str] | None = None) -> None:
        self.aliases = aliases or {}
        self.asked: list[str] = []

    def describe_key(self, KeyId):  # noqa: N803
        self.asked.append(KeyId)
        if KeyId not in self.aliases:
            raise ResourceNotFoundException(KeyId)  # KMS calls it NotFoundException
        return {"KeyMetadata": {"KeyId": self.aliases[KeyId], "KeyState": "Enabled"}}


def _account():
    """One account holding this environment's residue next to everyone else's."""
    lam = StubLambda({
        INTERCEPTOR: {"tags": MANAGED, "vpc": VPC},
        **{name: {"tags": MANAGED, "vpc": VPC} for name in FOREIGN_INTERCEPTORS},
        OWN_EVALFN: {"tags": OWN},
        **{name: {"tags": tags} for name, tags in FOREIGN_EVALFNS.items()},
    })
    as_list = lambda tags: [{"Key": k, "Value": v} for k, v in tags.items()]  # noqa: E731
    iam = Iam(
        roles={
            INTERCEPTOR: as_list(MANAGED),
            **{name: as_list(MANAGED) for name in FOREIGN_INTERCEPTORS},
            OWN_EVALFN: as_list(OWN), ORPHAN_EVALFN_ROLE: as_list(OWN),
            **{name: as_list(tags) for name, tags in FOREIGN_EVALFNS.items()},
        },
        inline={OWN_EVALFN: ["launchpad-evalfn-logs"],
                INTERCEPTOR: ["launchpad-policy-interceptor"]},
    )
    logs = StubLogs({
        INTERCEPTOR_GROUP: dict(MANAGED),
        **{f"/aws/lambda/{name}": dict(MANAGED) for name in FOREIGN_INTERCEPTORS},
        f"/aws/lambda/{OWN_EVALFN}": dict(OWN),
        **{f"/aws/lambda/{name}": dict(tags) for name, tags in FOREIGN_EVALFNS.items()},
    })
    return lam, iam, logs


OWN_CONNECTIONS = {"connection-api-key": ["lpconn-t1-crm-key"],
                   "connection-oauth2": ["lpconn-t1-team-idp"]}
FOREIGN_PROVIDERS = [
    "crm-key", "team-idp",                         # names without the prefix
    "lpconn-p9-crm-key", "lpconn-n1-team-idp",     # other environments' Connections
    "lpconn-t10-crm-key", "lpconn-t1-", "lpconn-t1", "xlpconn-t1-crm-key",  # look-alikes
    "launchpad-litellm-t1", "launchpad-gw-m2m-t1",  # this environment's, but not Connections
]


def _control() -> StubControl:
    def providers(kind: str, names: list[str]) -> list[dict]:
        return [{"name": n, "credentialProviderArn": f"{VAULT}/{kind}credentialprovider/{n}"}
                for n in names]

    return StubControl(
        api_key_providers=providers(
            "apikey", [*FOREIGN_PROVIDERS, *OWN_CONNECTIONS["connection-api-key"]]),
        oauth_providers=providers(
            "oauth2", [*FOREIGN_PROVIDERS, *OWN_CONNECTIONS["connection-oauth2"]]),
    )


def _wire(monkeypatch, *, control=None, lam=None, iam=None, logs=None, ec2=None, kms=None,
          cloudformation=None):
    clients = {
        "bedrock-agentcore-control": control or StubControl(),
        "lambda": lam or StubLambda(), "iam": iam or Iam(), "logs": logs or StubLogs(),
        "ec2": ec2 or StubEc2([[]]), "kms": kms or StubKms(),
        "cloudformation": cloudformation or StubCloudFormation(exists=False),
    }

    def no_stack(region, name=None):
        raise Exception("ValidationError: Stack does not exist")

    monkeypatch.setattr(teardown.bs, "_client", lambda service, region: clients[service])
    monkeypatch.setattr(teardown.bs, "get_stack_outputs", no_stack)
    monkeypatch.setattr(teardown.time, "sleep", lambda _s: None)
    monkeypatch.delenv(teardown.EC2_STACK_NAME_ENV, raising=False)
    return clients


def _of(targets, *kinds) -> list[tuple[str, str]]:
    return [(kind, identifier) for kind, identifier, _ in targets if kind in kinds]


INTERCEPTOR_KINDS = (teardown.INTERCEPTOR_FUNCTION_KIND, teardown.INTERCEPTOR_ROLE_KIND,
                     teardown.INTERCEPTOR_LOG_GROUP_KIND)
EVAL_KINDS = (teardown.EVAL_FUNCTION_KIND, teardown.EVAL_FUNCTION_ROLE_KIND,
              teardown.EVAL_FUNCTION_LOG_GROUP_KIND)


# ── the policy interceptor ───────────────────────────────────────────────────────────


def test_the_interceptor_is_listed_by_exact_name_and_nobody_elses_is_even_read(monkeypatch):
    lam, iam, logs = _account()
    _wire(monkeypatch, lam=lam, iam=iam, logs=logs)
    targets = teardown.collect_targets(REGION)
    # the role last: Lambda removes the function's network interfaces with it
    assert _of(targets, *INTERCEPTOR_KINDS) == [
        (teardown.INTERCEPTOR_FUNCTION_KIND, INTERCEPTOR),
        (teardown.INTERCEPTOR_LOG_GROUP_KIND, INTERCEPTOR_GROUP),
        (teardown.INTERCEPTOR_ROLE_KIND, INTERCEPTOR),
    ]
    assert lam.reads == [INTERCEPTOR]
    assert not set(FOREIGN_INTERCEPTORS) & {kw["RoleName"] for kw in iam.ops("list_role_tags")}


@pytest.mark.parametrize("tags", [{}, {"launchpad:managed": "false"}, {"team": "x"}])
def test_an_interceptor_named_resource_bootstrap_did_not_tag_is_kept_and_said_so(
        monkeypatch, capsys, tags):
    lam = StubLambda({INTERCEPTOR: {"tags": tags, "vpc": VPC}})
    iam = Iam(roles={INTERCEPTOR: [{"Key": k, "Value": v} for k, v in tags.items()]})
    _wire(monkeypatch, lam=lam, iam=iam)
    assert _of(teardown.collect_targets(REGION), *INTERCEPTOR_KINDS) == []
    out = capsys.readouterr().out
    assert f"keeping Lambda function {INTERCEPTOR}" in out
    assert f"keeping role {INTERCEPTOR}" in out and "by hand" in out


def test_the_interceptor_goes_after_its_gateway_and_before_the_stacks(monkeypatch):
    lam, iam, logs = _account()
    control = StubControl(gateways=[{"gatewayId": "gw-1", "name": "launchpad-gw-t1"}])
    _wire(monkeypatch, control=control, lam=lam, iam=iam, logs=logs,
          cloudformation=StubCloudFormation(exists=True))
    monkeypatch.setenv(teardown.EC2_STACK_NAME_ENV, "launchpad-cn-ec2-t1")
    kinds = [kind for kind, _, _ in teardown.collect_targets(REGION)]
    assert kinds.index("gateway") < kinds.index(teardown.INTERCEPTOR_FUNCTION_KIND)
    # after the function is gone: the wait, then the role Lambda needed for it, then the stack
    wait = kinds.index(teardown.INTERCEPTOR_NETWORK_KIND)
    assert kinds.index(teardown.INTERCEPTOR_FUNCTION_KIND) < wait
    assert kinds[wait + 1:wait + 3] == [teardown.INTERCEPTOR_ROLE_KIND, "ec2-stack"]


def test_the_role_waits_for_the_interfaces_with_or_without_a_host_stack(monkeypatch):
    """With the role deleted right after the function, Lambda cannot
    remove its two interfaces any more, and the host stack ends in DELETE_FAILED on them."""
    lam, iam, logs = _account()
    _wire(monkeypatch, lam=lam, iam=iam, logs=logs)  # LAUNCHPAD_EC2_STACK_NAME not set
    kinds = [kind for kind, _, _ in teardown.collect_targets(REGION)]
    wait = kinds.index(teardown.INTERCEPTOR_NETWORK_KIND)
    assert kinds[wait + 1] == teardown.INTERCEPTOR_ROLE_KIND and "ec2-stack" not in kinds


def test_no_wait_without_a_vpc_attachment(monkeypatch):
    lam, iam, logs = _account()
    lam.functions[INTERCEPTOR]["vpc"] = None
    _wire(monkeypatch, lam=lam, iam=iam, logs=logs,
          cloudformation=StubCloudFormation(exists=True))
    monkeypatch.setenv(teardown.EC2_STACK_NAME_ENV, "launchpad-cn-ec2-t1")
    targets = teardown.collect_targets(REGION)
    assert _of(targets, "ec2-stack") == [("ec2-stack", "launchpad-cn-ec2-t1")]
    assert _of(targets, teardown.INTERCEPTOR_NETWORK_KIND) == []
    kinds = [kind for kind, _, _ in targets]
    assert kinds.index(teardown.INTERCEPTOR_ROLE_KIND) == kinds.index(
        teardown.INTERCEPTOR_FUNCTION_KIND) + 1


class HostStackWithInterceptorGroup(StubCloudFormation):
    """The host stack as a later run finds it: its interceptor security group is still there."""

    def describe_stack_resource(self, StackName, LogicalResourceId):  # noqa: N803
        assert LogicalResourceId == "PolicyInterceptorSecurityGroup"
        return {"StackResourceDetail": {"PhysicalResourceId": "sg-0aa"}}


def test_a_later_run_finds_the_interfaces_through_the_host_stack(monkeypatch):
    """The function and its role are gone, the host stack is DELETE_FAILED: the run that
    follows still has to find the interfaces, or it fails the same way again."""
    ec2 = StubEc2([[_eni("eni-1", "available"), _eni("eni-2", "available")], []])
    _wire(monkeypatch, ec2=ec2, cloudformation=HostStackWithInterceptorGroup(exists=True))
    monkeypatch.setenv(teardown.EC2_STACK_NAME_ENV, "launchpad-cn-ec2-t1")
    targets = teardown.collect_targets(REGION)
    assert _of(targets, teardown.INTERCEPTOR_NETWORK_KIND, "ec2-stack") == [
        (teardown.INTERCEPTOR_NETWORK_KIND, "sg-0aa|"), ("ec2-stack", "launchpad-cn-ec2-t1")]
    teardown.delete_target(teardown.INTERCEPTOR_NETWORK_KIND, "sg-0aa|", REGION)
    assert ec2.filters[0] == [{"Name": "group-id", "Values": ["sg-0aa"]}]
    assert ec2.deleted == ["eni-1", "eni-2"]


def test_the_wait_names_the_interceptors_own_security_group_and_subnets(monkeypatch):
    lam, iam, logs = _account()
    _wire(monkeypatch, lam=lam, iam=iam, logs=logs,
          cloudformation=StubCloudFormation(exists=True))
    monkeypatch.setenv(teardown.EC2_STACK_NAME_ENV, "launchpad-cn-ec2-t1")
    [(kind, network)] = _of(teardown.collect_targets(REGION), teardown.INTERCEPTOR_NETWORK_KIND)
    assert network == NETWORK  # sorted, so a re-run names the same thing


def test_the_wait_polls_until_lambda_has_released_the_interfaces(monkeypatch):
    ec2 = StubEc2([["eni-1", "eni-2"], ["eni-2"], []])
    _wire(monkeypatch, ec2=ec2)
    teardown.delete_target(teardown.INTERCEPTOR_NETWORK_KIND, NETWORK, REGION)
    assert len(ec2.filters) == 3
    assert ec2.filters[0] == [{"Name": "group-id", "Values": ["sg-0aa"]},
                              {"Name": "subnet-id", "Values": ["subnet-0a", "subnet-0b"]}]


def test_the_wait_gives_up_after_its_budget_and_says_what_is_left(monkeypatch):
    ec2 = StubEc2([["eni-stuck"]])
    _wire(monkeypatch, ec2=ec2)
    clock = iter(range(0, 10_000, 400))
    monkeypatch.setattr(teardown.time, "monotonic", lambda: next(clock))
    with pytest.raises(RuntimeError, match="eni-stuck in-use"):
        teardown.delete_target(teardown.INTERCEPTOR_NETWORK_KIND, NETWORK, REGION)
    assert 2 <= len(ec2.filters) <= 5  # bounded by the 20-minute budget, not forever
    assert ec2.deleted == []           # an interface Lambda still holds is never deleted


def test_an_interface_lambda_let_go_of_and_left_behind_is_deleted(monkeypatch, capsys):
    """Hours after a teardown both interfaces can still be there, unattached."""
    ec2 = StubEc2([["eni-1", "eni-2"],
                   [_eni("eni-1", "available"), _eni("eni-2", "available")], []])
    _wire(monkeypatch, ec2=ec2)
    teardown.delete_target(teardown.INTERCEPTOR_NETWORK_KIND, NETWORK, REGION)
    assert ec2.deleted == ["eni-1", "eni-2"]
    out = capsys.readouterr().out
    assert "deleted network interface eni-1 (unattached, AWS Lambda VPC ENI-" in out


@pytest.mark.parametrize("foreign", [
    _eni("eni-x", "available", function="launchpad-policy-interceptor-t1x"),
    _eni("eni-x", "available", function="launchpad-policy-interceptor"),
    {"NetworkInterfaceId": "eni-x", "Status": "available", "Description": "somebody's own"},
    {"NetworkInterfaceId": "eni-x", "Status": "available"},
])
def test_an_unattached_interface_that_is_not_this_interceptors_is_never_deleted(
        monkeypatch, foreign):
    ec2 = StubEc2([[_eni("eni-1", "available"), foreign]])
    _wire(monkeypatch, ec2=ec2)
    clock = iter(range(0, 10_000, 400))
    monkeypatch.setattr(teardown.time, "monotonic", lambda: next(clock))
    with pytest.raises(RuntimeError, match="eni-x available"):
        teardown.delete_target(teardown.INTERCEPTOR_NETWORK_KIND, NETWORK, REGION)
    assert ec2.deleted == []


def test_deleting_the_interceptor_removes_exactly_its_three_resources(monkeypatch):
    lam, iam, logs = _account()
    _wire(monkeypatch, lam=lam, iam=iam, logs=logs)
    for kind, identifier in _of(teardown.collect_targets(REGION), *INTERCEPTOR_KINDS):
        teardown.delete_target(kind, identifier, REGION)
    assert lam.deleted == [INTERCEPTOR] and logs.deleted == [INTERCEPTOR_GROUP]
    # the role's inline policy first, or IAM refuses the role
    assert iam.ops("delete_role_policy") == [
        {"RoleName": INTERCEPTOR, "PolicyName": "launchpad-policy-interceptor"}]
    assert iam.ops("delete_role") == [{"RoleName": INTERCEPTOR}]
    assert set(FOREIGN_INTERCEPTORS) <= set(lam.functions)


@pytest.mark.parametrize("kind_attr, identifier", [
    *[("INTERCEPTOR_FUNCTION_KIND", name) for name in FOREIGN_INTERCEPTORS],
    *[("INTERCEPTOR_ROLE_KIND", name) for name in FOREIGN_INTERCEPTORS],
    *[("INTERCEPTOR_LOG_GROUP_KIND", f"/aws/lambda/{name}") for name in FOREIGN_INTERCEPTORS],
])
def test_another_environments_interceptor_is_refused_even_when_handed_over(
        monkeypatch, kind_attr, identifier):
    """The second lock: `delete_target` trusts no list."""
    lam, iam, logs = _account()
    _wire(monkeypatch, lam=lam, iam=iam, logs=logs)
    with pytest.raises(teardown.NotThisEnvironmentsResource):
        teardown.delete_target(getattr(teardown, kind_attr), identifier, REGION)
    assert lam.deleted == [] and logs.deleted == [] and iam.ops("delete_role") == []


def test_a_tag_removed_between_listing_and_deleting_stops_the_delete(monkeypatch):
    lam, iam, logs = _account()
    _wire(monkeypatch, lam=lam, iam=iam, logs=logs)
    lam.functions[INTERCEPTOR]["tags"] = {}
    iam.roles[INTERCEPTOR] = []
    for kind in (teardown.INTERCEPTOR_FUNCTION_KIND, teardown.INTERCEPTOR_ROLE_KIND):
        with pytest.raises(teardown.NotThisEnvironmentsResource):
            teardown.delete_target(kind, INTERCEPTOR, REGION)
    assert lam.deleted == [] and iam.ops("delete_role") == []


def test_a_resource_already_gone_is_not_an_error(monkeypatch):
    _wire(monkeypatch)  # an empty account
    teardown.delete_target(teardown.INTERCEPTOR_FUNCTION_KIND, INTERCEPTOR, REGION)
    teardown.delete_target(teardown.INTERCEPTOR_ROLE_KIND, INTERCEPTOR, REGION)
    teardown.delete_target(teardown.INTERCEPTOR_LOG_GROUP_KIND, INTERCEPTOR_GROUP, REGION)
    teardown.delete_target(teardown.EVAL_FUNCTION_KIND, OWN_EVALFN, REGION)
    teardown.delete_target(teardown.EVAL_FUNCTION_ROLE_KIND, OWN_EVALFN, REGION)
    teardown.delete_target(
        teardown.EVAL_FUNCTION_LOG_GROUP_KIND, f"/aws/lambda/{OWN_EVALFN}", REGION)


# ── code-evaluator functions ─────────────────────────────────────────────────────────


def test_only_this_environments_code_evaluators_are_listed(monkeypatch):
    lam, iam, logs = _account()
    _wire(monkeypatch, lam=lam, iam=iam, logs=logs)
    assert _of(teardown.collect_targets(REGION), *EVAL_KINDS) == [
        (teardown.EVAL_FUNCTION_KIND, OWN_EVALFN),
        (teardown.EVAL_FUNCTION_ROLE_KIND, ORPHAN_EVALFN_ROLE),  # no function, still found
        (teardown.EVAL_FUNCTION_ROLE_KIND, OWN_EVALFN),
        (teardown.EVAL_FUNCTION_LOG_GROUP_KIND, f"/aws/lambda/{OWN_EVALFN}"),
    ]
    # tags are read for evaluator-shaped names only — never for the rest of the account
    assert all(name.startswith("launchpad-evalfn-") for name in lam.tag_reads)
    assert all(name.startswith("/aws/lambda/launchpad-evalfn-") for name in logs.tag_reads)


def test_deleting_a_code_evaluator_checks_its_tags_again(monkeypatch):
    lam, iam, logs = _account()
    _wire(monkeypatch, lam=lam, iam=iam, logs=logs)
    for kind, identifier in _of(teardown.collect_targets(REGION), *EVAL_KINDS):
        teardown.delete_target(kind, identifier, REGION)
    assert lam.deleted == [OWN_EVALFN]
    assert iam.ops("delete_role") == [{"RoleName": ORPHAN_EVALFN_ROLE}, {"RoleName": OWN_EVALFN}]
    assert iam.ops("delete_role_policy") == [
        {"RoleName": OWN_EVALFN, "PolicyName": "launchpad-evalfn-logs"}]
    assert logs.deleted == [f"/aws/lambda/{OWN_EVALFN}"]
    assert set(FOREIGN_EVALFNS) <= set(lam.functions)


@pytest.mark.parametrize("name", sorted(FOREIGN_EVALFNS))
def test_a_code_evaluator_of_another_environment_is_refused_even_when_handed_over(
        monkeypatch, name):
    lam, iam, logs = _account()
    _wire(monkeypatch, lam=lam, iam=iam, logs=logs)
    for kind, identifier in ((teardown.EVAL_FUNCTION_KIND, name),
                             (teardown.EVAL_FUNCTION_ROLE_KIND, name),
                             (teardown.EVAL_FUNCTION_LOG_GROUP_KIND, f"/aws/lambda/{name}")):
        with pytest.raises(teardown.NotThisEnvironmentsResource):
            teardown.delete_target(kind, identifier, REGION)
    assert lam.deleted == [] and logs.deleted == [] and iam.ops("delete_role") == []


# ── Connections ──────────────────────────────────────────────────────────────────────


def test_only_this_environments_connections_are_listed(monkeypatch):
    _wire(monkeypatch, control=_control())
    assert _of(teardown.collect_targets(REGION), *teardown.CONNECTION_KINDS) == [
        ("connection-api-key", "lpconn-t1-crm-key"),
        ("connection-oauth2", "lpconn-t1-team-idp"),
    ]


def test_deleting_a_connection_refuses_any_name_without_this_environments_prefix(monkeypatch):
    control = _control()
    _wire(monkeypatch, control=control)
    for kind in teardown.CONNECTION_KINDS:
        for name in FOREIGN_PROVIDERS:
            with pytest.raises(ForeignCredentialError):
                teardown.delete_target(kind, name, REGION)
    assert control.ops("delete_api_key_credential_provider") == []
    assert control.ops("delete_oauth2_credential_provider") == []
    teardown.delete_target("connection-api-key", "lpconn-t1-crm-key", REGION)
    teardown.delete_target("connection-oauth2", "lpconn-t1-team-idp", REGION)
    assert control.ops("delete_api_key_credential_provider") == [{"name": "lpconn-t1-crm-key"}]
    assert control.ops("delete_oauth2_credential_provider") == [{"name": "lpconn-t1-team-idp"}]


# ── the key the host stack keeps ─────────────────────────────────────────────────────


def test_the_retained_signing_key_is_reported_with_its_id_and_never_deleted(monkeypatch, capsys):
    kms = StubKms({"alias/launchpad-principal-t1": "key-own-1",
                   "alias/launchpad-principal": "key-bare", "alias/launchpad-principal-p9": "k"})
    _wire(monkeypatch, kms=kms, cloudformation=StubCloudFormation(exists=True))
    monkeypatch.setenv(teardown.EC2_STACK_NAME_ENV, "launchpad-cn-ec2-t1")
    targets = teardown.collect_targets(REGION)
    out = capsys.readouterr().out
    assert kms.asked == ["alias/launchpad-principal-t1"]
    assert "keeping KMS key key-own-1" in out
    assert ("schedule-key-deletion --key-id key-own-1 --pending-window-in-days 30 "
            f"--region {REGION}") in out
    assert not [t for t in targets if "key" in t[0] and "parameter" not in t[0]]


def test_the_key_is_not_looked_up_when_the_host_stack_is_not_a_target(monkeypatch, capsys):
    kms = StubKms({"alias/launchpad-principal-t1": "key-own-1"})
    _wire(monkeypatch, kms=kms)
    teardown.collect_targets(REGION)
    assert kms.asked == [] and "KMS" not in capsys.readouterr().out


# ── no environment name: nothing ─────────────────────────────────────────────────────


@pytest.mark.parametrize("env_name", ["", "default"])
def test_without_a_usable_environment_name_nothing_is_listed_and_nothing_is_asked(
        monkeypatch, capsys, env_name):
    lam, iam, logs = _account()
    control, kms = _control(), StubKms({"alias/launchpad-principal": "key-bare"})
    monkeypatch.setattr(naming, "current_env_name", lambda: env_name)
    assert teardown._interceptor_targets(lam, iam, logs) == ([], "")
    assert teardown._eval_function_targets(lam, iam, logs) == []
    assert teardown._connection_targets(control) == []
    teardown.note_retained_principal_key(kms, REGION)
    assert lam.reads == [] and lam.tag_reads == [] and logs.tag_reads == []
    assert iam.calls == [] and control.calls == [] and kms.asked == []
    assert capsys.readouterr().out == ""
    # … and the delete branches refuse too, whatever they are handed
    _wire(monkeypatch, control=control, lam=lam, iam=iam, logs=logs)
    for kind, identifier in (
        (teardown.INTERCEPTOR_FUNCTION_KIND, "launchpad-policy-interceptor"),
        (teardown.INTERCEPTOR_LOG_GROUP_KIND, "/aws/lambda/launchpad-policy-interceptor"),
        (teardown.EVAL_FUNCTION_KIND, "launchpad-evalfn-op-bare"),
        ("connection-api-key", "crm-key"),
    ):
        with pytest.raises(ValueError):
            teardown.delete_target(kind, identifier, REGION)
    assert lam.deleted == [] and logs.deleted == []
    assert control.ops("delete_api_key_credential_provider") == []


# ── the run as a whole ───────────────────────────────────────────────────────────────


def _run_main(monkeypatch, *argv):
    monkeypatch.setattr(teardown.sys, "argv", ["teardown.py", *argv])
    monkeypatch.setattr(teardown, "memory_domain_target", lambda region, env_name: None)
    return teardown.main()


@pytest.mark.parametrize("argv", [("--env", "t1"), ("--env", "t1", "--dry-run"),
                                  ("--env", "t1", "--dry-run", "--yes")])
def test_the_default_is_a_dry_run_that_lists_and_deletes_nothing(
        monkeypatch, capsys, argv):
    lam, iam, logs = _account()
    control = _control()
    clients = _wire(monkeypatch, control=control, lam=lam, iam=iam, logs=logs,
                    ec2=StubEc2([["eni-1"]]), cloudformation=StubCloudFormation(exists=True))
    monkeypatch.setenv(teardown.EC2_STACK_NAME_ENV, "launchpad-cn-ec2-t1")
    assert _run_main(monkeypatch, *argv) == 0
    out = capsys.readouterr().out
    for listed in (f"[{teardown.INTERCEPTOR_FUNCTION_KIND}] {INTERCEPTOR}",
                   f"[{teardown.EVAL_FUNCTION_KIND}] {OWN_EVALFN}",
                   "[connection-oauth2] lpconn-t1-team-idp",
                   f"[{teardown.INTERCEPTOR_NETWORK_KIND}] {NETWORK}"):
        assert listed in out
    assert "dry-run — nothing deleted" in out
    assert lam.deleted == [] and logs.deleted == [] and iam.ops("delete_role") == []
    assert control.ops("delete_api_key_credential_provider") == []
    assert clients["cloudformation"].ops("delete_stack") == []
    assert clients["ec2"].filters == []  # a dry run does not wait either


def test_a_confirmed_run_deletes_the_function_then_waits_then_deletes_the_host_stack(
        monkeypatch, capsys):
    lam, iam, logs = _account()
    order: list[str] = []
    real_delete = teardown.delete_target

    def recording(kind, identifier, region):
        order.append(kind)
        return real_delete(kind, identifier, region)

    clients = _wire(monkeypatch, control=_control(), lam=lam, iam=iam, logs=logs,
                    ec2=StubEc2([["eni-1"], []]), cloudformation=StubCloudFormation(exists=True))
    monkeypatch.setenv(teardown.EC2_STACK_NAME_ENV, "launchpad-cn-ec2-t1")
    monkeypatch.setattr(teardown, "delete_target", recording)
    assert _run_main(monkeypatch, "--env", "t1", "--yes") == 0
    assert order.index(teardown.INTERCEPTOR_FUNCTION_KIND) \
        < order.index(teardown.INTERCEPTOR_NETWORK_KIND) < order.index("ec2-stack")
    assert lam.deleted == [INTERCEPTOR, OWN_EVALFN]
    assert len(clients["ec2"].filters) == 2  # one read with an interface left, one without
    assert clients["cloudformation"].ops("delete_stack") == [{"StackName": "launchpad-cn-ec2-t1"}]
    out = capsys.readouterr().out
    assert "failed" not in out and "teardown complete" in out
    assert order.index(teardown.INTERCEPTOR_NETWORK_KIND) \
        < order.index(teardown.INTERCEPTOR_ROLE_KIND) < order.index("ec2-stack")
    # the host stack's deletion is waited on, not only asked for
    assert clients["cloudformation"].waiters == [("stack_delete_complete", {
        "StackName": "launchpad-cn-ec2-t1",
        "WaiterConfig": teardown.HOST_STACK_DELETE_WAITER_CONFIG})]


def test_a_run_whose_wait_runs_out_leaves_the_role_and_the_host_stack_and_exits_1(
        monkeypatch, capsys):
    """A teardown must not print "complete (best-effort)" and exit 0 with the host
    stack in DELETE_FAILED. A run that could not finish says which steps, and fails."""
    lam, iam, logs = _account()
    clients = _wire(monkeypatch, control=_control(), lam=lam, iam=iam, logs=logs,
                    ec2=StubEc2([["eni-stuck"]]), cloudformation=StubCloudFormation(exists=True))
    monkeypatch.setenv(teardown.EC2_STACK_NAME_ENV, "launchpad-cn-ec2-t1")
    clock = iter(range(0, 100_000, 400))
    monkeypatch.setattr(teardown.time, "monotonic", lambda: next(clock))
    assert _run_main(monkeypatch, "--env", "t1", "--yes") == 1
    # Lambda can still remove the interface with the role; the stack would fail on it
    assert {"RoleName": INTERCEPTOR} not in iam.ops("delete_role")
    assert clients["cloudformation"].ops("delete_stack") == []
    captured = capsys.readouterr()
    assert "teardown complete" not in captured.out
    assert "teardown NOT complete: 3 of " in captured.err
    for step in (f"[{teardown.INTERCEPTOR_NETWORK_KIND}] {NETWORK}: 1 network interface(s)",
                 f"[{teardown.INTERCEPTOR_ROLE_KIND}] {INTERCEPTOR}: not attempted",
                 "[ec2-stack] launchpad-cn-ec2-t1: not attempted"):
        assert step in captured.err
    # everything that does not depend on the interfaces was still deleted
    assert lam.deleted == [INTERCEPTOR, OWN_EVALFN]


class HostStackThatFailsToDelete(StubCloudFormation):
    """CloudFormation when the host stack cannot go: the delete ends in DELETE_FAILED."""

    def get_waiter(self, name):
        class _Waiter:
            def wait(_self, **kwargs):
                raise Exception("Waiter StackDeleteComplete failed")

        return _Waiter()

    def describe_stacks(self, **kwargs):
        return {"Stacks": [{"StackName": kwargs["StackName"], "StackStatus": "DELETE_FAILED"}]}

    def describe_stack_resources(self, StackName):  # noqa: N803
        return {"StackResources": [
            {"LogicalResourceId": "Instance", "ResourceStatus": "DELETE_COMPLETE"},
            {"LogicalResourceId": "PolicyInterceptorSecurityGroup",
             "ResourceStatus": "DELETE_FAILED",
             "ResourceStatusReason": "resource sg-0aa has a dependent object"},
        ]}


def test_a_host_stack_that_ends_in_delete_failed_fails_the_run_and_names_what_held_it(
        monkeypatch, capsys):
    lam, iam, logs = _account()
    _wire(monkeypatch, control=_control(), lam=lam, iam=iam, logs=logs,
          ec2=StubEc2([[]]), cloudformation=HostStackThatFailsToDelete(exists=True))
    monkeypatch.setenv(teardown.EC2_STACK_NAME_ENV, "launchpad-cn-ec2-t1")
    assert _run_main(monkeypatch, "--env", "t1", "--yes") == 1
    err = capsys.readouterr().err
    assert "teardown NOT complete: 1 of " in err
    assert ("[ec2-stack] launchpad-cn-ec2-t1: launchpad-cn-ec2-t1 was not deleted: it is "
            "DELETE_FAILED; not deleted: PolicyInterceptorSecurityGroup (resource sg-0aa has "
            "a dependent object)") in err


# ── the log groups of the stacks' own functions ─────────────────────────────────────

STACK_FUNCTION_GROUPS = [
    "/aws/lambda/launchpad-base-t1-CustomS3AutoDeleteObjectsCustomR-ABCDEF012345",
    "/aws/lambda/launchpad-memory-domain-t1-AWS679f53fac002430cb0da5b7982bd22-ABCDEF012345",
]
OTHER_STACK_FUNCTION_GROUPS = [
    "/aws/lambda/launchpad-base-CustomS3AutoDeleteObjectsCustomR-aaaaaaaaaaaa",       # no suffix
    "/aws/lambda/launchpad-base-t1x-CustomS3AutoDeleteObjectsCustomR-bbbbbbbbbbbb",   # t1x
    "/aws/lambda/launchpad-base-p9-CustomS3AutoDeleteObjectsCustomR-cccccccccccc",
    "/aws/lambda/launchpad-memory-domain-t10-AWS679f53fac002430cb0da5b7982bd22-dddd",
]


def test_the_log_groups_of_this_environments_stack_functions_are_deleted_last(monkeypatch):
    """The group of the base stack's bucket-emptying function is not left behind."""
    logs = StubLogs({name: {} for name in [*STACK_FUNCTION_GROUPS, *OTHER_STACK_FUNCTION_GROUPS]})
    _wire(monkeypatch, logs=logs)
    targets = teardown.collect_targets(REGION)
    assert _of(targets, teardown.STACK_FUNCTION_LOG_GROUP_KIND) == [
        (teardown.STACK_FUNCTION_LOG_GROUP_KIND, name) for name in STACK_FUNCTION_GROUPS]
    for kind, identifier in _of(targets, teardown.STACK_FUNCTION_LOG_GROUP_KIND):
        teardown.delete_target(kind, identifier, REGION)
    assert logs.deleted == STACK_FUNCTION_GROUPS
    for name in OTHER_STACK_FUNCTION_GROUPS:
        with pytest.raises(teardown.NotThisEnvironmentsResource):
            teardown.delete_target(teardown.STACK_FUNCTION_LOG_GROUP_KIND, name, REGION)
    assert logs.deleted == STACK_FUNCTION_GROUPS


def test_a_run_says_that_the_host_state_stack_is_not_its_to_delete(monkeypatch, capsys):
    _wire(monkeypatch, cloudformation=StubCloudFormation(exists=True))
    assert _run_main(monkeypatch, "--env", "t1", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "not a target: the host state stack launchpad-cn-host-state-t1" in out
    assert "launchpad-role-boundary-t1" in out and "by hand" in out


def test_the_help_says_which_code_evaluators_are_never_matched(monkeypatch, capsys):
    """`--help` names the unmatched ones by the fact the script reads: the two tags."""
    monkeypatch.setattr("sys.argv", ["teardown.py", "--help"])
    with pytest.raises(SystemExit) as exited:
        teardown.main()
    assert exited.value.code == 0
    said = " ".join(capsys.readouterr().out.split())
    assert ("each resource is matched by its own tags: launchpad:managed AND launchpad:env = "
            "this environment. One without both tags — the frozen environment's are such — "
            "is never matched") in said
