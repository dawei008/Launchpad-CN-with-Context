"""`stacks/naming.py` — the EnvName suffix rule and its guarantees.

1. There is no unsuffixed form: an empty or absent environment name is refused by the
   helper, by the context reader and by a synth — names without a suffix may belong to
   an environment whose stacks carry no suffix, in the same account.
2. With `-c env_name=t1`, every name of the three stacks — the environment's own
   OpenSearch domain stack included — ends in `-t1` (SSM paths carry `/t1/`), still
   starts with the prefix the EC2 ops role's IAM wildcards match on, and stays inside
   each service's own name limit even for the longest allowed env name.
"""

import json
import re

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from stacks.base_stack import LaunchpadBaseStack
from stacks.memory_domain_stack import DOMAIN_STACK_NAME, LaunchpadMemoryDomainStack
from stacks.memory_stack import LaunchpadMemoryStack
from stacks.naming import (
    ENV_NAME_MAX_LEN,
    ENV_NAME_PATTERN,
    env_name_from_context,
    suffixed,
    validate_env_name,
)

ACCOUNT = "111111111111"
REGION = "cn-northwest-1"

# The CloudFormation property that carries each resource type's physical name.
NAME_PROPS = {
    "AWS::IAM::Role": "RoleName",
    "AWS::S3::Bucket": "BucketName",
    "AWS::ECR::Repository": "RepositoryName",
    "AWS::CodeBuild::Project": "Name",
    "AWS::Lambda::Function": "FunctionName",
    "AWS::SQS::Queue": "QueueName",
    "AWS::OpenSearchService::Domain": "DomainName",
    "AWS::SSM::Parameter": "Name",
}

# Service limits for the name kinds this app fixes (characters).
NAME_LIMITS = {
    "AWS::IAM::Role": 64,
    "AWS::S3::Bucket": 63,
    "AWS::ECR::Repository": 256,
    "AWS::CodeBuild::Project": 255,
    "AWS::Lambda::Function": 64,
    "AWS::SQS::Queue": 80,
    "AWS::OpenSearchService::Domain": 28,
    "AWS::SSM::Parameter": 2048,
}


def _synth(env_name: str | None):
    """(base, memory) — as every test below reads them; the environment's domain stack is
    reachable as `base.node.root`'s third child (`_domain`)."""
    context = {} if env_name is None else {"env_name": env_name}
    app = cdk.App(context=context)
    env = cdk.Environment(account=ACCOUNT, region=REGION)
    base = LaunchpadBaseStack(app, suffixed("launchpad-base", env_name), env=env)
    domain = LaunchpadMemoryDomainStack(app, suffixed(DOMAIN_STACK_NAME, env_name), env=env)
    mem = LaunchpadMemoryStack(app, suffixed("launchpad-memory", env_name), base=base, env=env)
    mem.add_dependency(domain)
    return base, mem


def _domain(base):
    children = base.node.root.node.children
    return next(c for c in children if isinstance(c, LaunchpadMemoryDomainStack))


def _names_of(tpl: Template) -> dict:
    body = tpl.to_json()
    resources = {}
    for logical_id, res in body["Resources"].items():
        prop = NAME_PROPS.get(res["Type"])
        if prop and prop in res.get("Properties", {}):
            resources[logical_id] = {"type": res["Type"], "name": res["Properties"][prop]}
    exports = {
        key: out["Export"]["Name"]
        for key, out in body.get("Outputs", {}).items()
        if "Export" in out
    }
    return {"resources": dict(sorted(resources.items())), "exports": dict(sorted(exports.items()))}


def _snapshot_of(base, mem) -> dict:
    domain = _domain(base)
    return {
        "stacks": [base.stack_name, domain.stack_name, mem.stack_name],
        base.stack_name: _names_of(Template.from_stack(base)),
        domain.stack_name: _names_of(Template.from_stack(domain)),
        mem.stack_name: _names_of(Template.from_stack(mem)),
    }


# ── the helper itself ───────────────────────────────────────────────────────


@pytest.mark.parametrize("empty", ["", None])
def test_there_is_no_unsuffixed_form(empty):
    """An empty name does not return the base unchanged — that is a name without a
    suffix. It is refused, by every entry point of the rule."""
    with pytest.raises(ValueError, match="env_name is required"):
        suffixed("launchpad-base", empty)
    with pytest.raises(ValueError, match="env_name is required"):
        validate_env_name(empty)


def test_suffixed_appends_dash_env_at_the_end_exactly_once():
    assert suffixed("launchpad-base", "t1") == "launchpad-base-t1"
    assert suffixed("launchpad-agent-execution-role-cn-northwest-1", "t1") == (
        "launchpad-agent-execution-role-cn-northwest-1-t1"
    )
    assert suffixed("lp-memory-cn-northwest-1", "t1") == "lp-memory-cn-northwest-1-t1"
    # applying the rule to an already-suffixed base is a caller bug, not idempotent
    assert suffixed(suffixed("x", "t1"), "t1") == "x-t1-t1"


@pytest.mark.parametrize("bad", ["T1", "t-1", "t_1", "t1 ", " t1", "abcd", "t.1", "中"])
def test_env_name_rejects_anything_outside_the_pattern(bad):
    with pytest.raises(ValueError, match="env_name"):
        validate_env_name(bad)
    with pytest.raises(ValueError):
        suffixed("launchpad-base", bad)


@pytest.mark.parametrize("ok", ["a", "t1", "abc", "x99"])
def test_env_name_accepts_lowercase_alphanumerics_up_to_the_cap(ok):
    assert validate_env_name(ok) == ok
    assert re.fullmatch(ENV_NAME_PATTERN, ok)


@pytest.mark.parametrize("bad", ["1", "999", "1a", "2ab"])
def test_env_name_begins_with_a_letter(bad):
    """A name without a suffix ends in its region (`…-cn-northwest-1`); `suffixed()` makes
    every name of an environment end in `-<env>`. An environment called `1` would end the
    same way, and every pattern that tells environments apart by their ending (`*-1`)
    would take the unsuffixed names for its own."""
    with pytest.raises(ValueError, match="the first a letter"):
        validate_env_name(bad)
    assert not re.fullmatch(ENV_NAME_PATTERN, bad)


def test_env_name_pattern_is_the_one_the_other_two_layers_share():
    """The EC2 template's `EnvName` AllowedPattern and the backend's `Settings.env_name`
    validator must stay identical to this regex — the other suites assert the same
    literal, so a drift in any layer fails somewhere."""
    assert ENV_NAME_PATTERN == r"^[a-z][a-z0-9]{0,2}$"
    assert ENV_NAME_MAX_LEN == 3


def test_env_name_from_context_refuses_a_missing_or_empty_name():
    for app in (cdk.App(), cdk.App(context={"env_name": ""})):
        with pytest.raises(ValueError, match="env_name is required"):
            env_name_from_context(app.node)
    assert env_name_from_context(cdk.App(context={"env_name": "t1"}).node) == "t1"
    with pytest.raises(ValueError):
        env_name_from_context(cdk.App(context={"env_name": "Too-Long"}).node)


@pytest.mark.parametrize("env_name", [None, ""])
def test_no_stack_can_be_built_without_an_environment_name(env_name):
    """Not only `app.py` refuses: each stack reads the name itself, so nothing that
    constructs a stack directly can produce the unsuffixed names either."""
    context = {} if env_name is None else {"env_name": env_name}
    env = cdk.Environment(account=ACCOUNT, region=REGION)
    for build in (
        lambda app: LaunchpadBaseStack(app, "base", env=env),
        lambda app: LaunchpadMemoryDomainStack(app, "domain", env=env),
    ):
        with pytest.raises(ValueError, match="env_name is required"):
            build(cdk.App(context=context))


# ── env_name suffixes every fixed name, within limits ─────────────────────────


@pytest.fixture(scope="module")
def t1():
    return _synth("t1")


def test_stack_names_carry_the_suffix(t1):
    base, mem = t1
    assert (base.stack_name, mem.stack_name) == ("launchpad-base-t1", "launchpad-memory-t1")


def test_stack_names_include_the_environments_own_domain_stack(t1):
    base, mem = t1
    assert _snapshot_of(base, mem)["stacks"] == [
        "launchpad-base-t1", "launchpad-memory-domain-t1", "launchpad-memory-t1",
    ]


def test_every_fixed_physical_name_carries_the_suffix_exactly_once(t1):
    base, mem = t1
    snap = _snapshot_of(base, mem)
    seen = 0
    for stack in snap["stacks"]:
        for logical_id, entry in snap[stack]["resources"].items():
            seen += 1
            if entry["type"] == "AWS::SSM::Parameter":
                # /launchpad/memory-domain/<region>/<env>/<key>
                assert entry["name"].split("/")[-2] == "t1", logical_id
                continue
            assert entry["name"].endswith("-t1"), (logical_id, entry["name"])
            assert entry["name"].count("-t1") == 1, f"suffix applied twice on {logical_id}"
    # 5 in base, domain + admin role + 3 SSM parameters, 4 in memory
    assert seen == 5 + 5 + 4


def test_the_domain_stack_and_its_names_belong_to_the_environment(t1):
    """No environment produces the unsuffixed domain, admin role or SSM path: those are
    names without a suffix, and not a named environment's."""
    base, mem = t1
    names = {e["name"] for e in _snapshot_of(base, mem)["launchpad-memory-domain-t1"]
             ["resources"].values()}
    assert names == {
        f"lp-memory-{REGION}-t1",
        f"launchpad-memory-admin-{REGION}-t1",
        f"/launchpad/memory-domain/{REGION}/t1/endpoint",
        f"/launchpad/memory-domain/{REGION}/t1/arn",
        f"/launchpad/memory-domain/{REGION}/t1/admin-role-arn",
    }
    # the memory stack points at that same domain, role and parameter
    text = json.dumps(Template.from_stack(mem).to_json())
    assert f"domain/lp-memory-{REGION}-t1" in text
    assert f"role/launchpad-memory-admin-{REGION}-t1" in text
    assert f"/launchpad/memory-domain/{REGION}/t1/endpoint" in text
    assert f'domain/lp-memory-{REGION}"' not in text


def test_suffixed_names_keep_the_prefixes_the_ops_role_wildcards_match(t1):
    """infra/ec2/launchpad-cn-ec2.yaml scopes the ops role to role/launchpad-*,
    repository/launchpad-*, project/launchpad-* and sqs launchpad-memory-extract-*."""
    base, mem = t1
    snap = _snapshot_of(base, mem)
    for stack in (base, mem):
        for entry in snap[stack.stack_name]["resources"].values():
            if entry["type"] in ("AWS::IAM::Role", "AWS::ECR::Repository",
                                 "AWS::CodeBuild::Project"):
                assert entry["name"].startswith("launchpad-"), entry
            if entry["type"] == "AWS::SQS::Queue":
                assert entry["name"].startswith("launchpad-memory-extract-"), entry


def test_cross_stack_exports_follow_the_suffixed_stack_name(t1):
    base, mem = t1
    exports = _snapshot_of(base, mem)[base.stack_name]["exports"]
    assert exports, "the memory stack imports base outputs; exports must exist"
    for name in exports.values():
        assert name.startswith("launchpad-base-t1:"), name


def test_hand_built_queue_arn_in_the_exec_role_policy_uses_the_suffixed_queue(t1):
    """memory_stack.py builds the extraction queue's ARN by hand (no cross-stack
    token). It must name the *suffixed* queue or the hub exec role can never send."""
    _, mem = t1
    text = json.dumps(Template.from_stack(mem).to_json())
    assert "launchpad-memory-extract-cn-northwest-1-t1" in text
    assert ':launchpad-memory-extract-cn-northwest-1"' not in text


def test_longest_env_name_stays_inside_every_service_limit():
    longest = "z" * ENV_NAME_MAX_LEN
    base, mem = _synth(longest)
    snap = _snapshot_of(base, mem)
    for stack in (base, mem):
        for logical_id, entry in snap[stack.stack_name]["resources"].items():
            limit = NAME_LIMITS[entry["type"]]
            assert len(entry["name"]) <= limit, (logical_id, entry["name"], limit)
    # the binding constraint: the environment's OpenSearch domain name (28 characters)
    (domain,) = [
        e for e in snap[f"launchpad-memory-domain-{longest}"]["resources"].values()
        if e["type"] == "AWS::OpenSearchService::Domain"
    ]
    assert domain["name"] == f"lp-memory-{REGION}-{longest}"
    assert len(domain["name"]) <= 28
    assert re.fullmatch(r"[a-z][a-z0-9-]{2,27}", domain["name"])
    # stack names: CloudFormation allows 128
    assert max(len(base.stack_name), len(mem.stack_name)) <= 128


def test_env_name_context_is_validated_at_synth():
    with pytest.raises(ValueError, match="env_name"):
        _synth("Prod")
