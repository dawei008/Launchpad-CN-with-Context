"""scripts/teardown.py — discovery scope and per-kind deletion, with stub clients.

The script lives outside `backend/app`, so neither the client-funnel guard nor
`test_script_signatures.py` covers it; these tests load it by path and exercise
`collect_targets` / `delete_target` against an in-memory account.
"""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "teardown.py"

GW_ID = "gw-launchpad-0001"
KB_GW_ID = "gw-kb-0002"
OTHER_GW_ID = "gw-other-0003"
SHARED_ROLE = "launchpad-agent-execution-role"
# The suite runs as the environment `t1` (tests/conftest.py): every name the script looks
# for carries it. The unsuffixed names are the default environment's.
ENV = "t1"
GATEWAY = "launchpad-gw-t1"
KB_GATEWAY = "launchpad-kb-gw-t1"
M2M_PROVIDER = "launchpad-gw-m2m-t1"
BASE_STACK = "launchpad-base-t1"
MEMORY_STACK = "launchpad-memory-t1"
ORPHAN_ROLE = "launchpad-agent-foo-12345678"


def _load_teardown_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("launchpad_teardown_script", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


teardown = _load_teardown_script()


class _Calls:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def _record(self, op: str, **kwargs):
        self.calls.append((op, kwargs))
        return {}

    def ops(self, op: str) -> list[dict]:
        return [kw for name, kw in self.calls if name == op]


class StubControl(_Calls):
    """bedrock-agentcore-control with a configurable account."""

    def __init__(self, *, gateways=(), targets=None, api_key_providers=(), oauth_providers=()):
        super().__init__()
        self.gateways = list(gateways)
        self.targets = dict(targets or {})  # gateway_id -> [target summaries]
        self.api_key_providers = list(api_key_providers)
        self.oauth_providers = list(oauth_providers)

    # --- listings -----------------------------------------------------------
    def list_gateways(self, **kwargs):
        return {"items": self.gateways}

    def list_gateway_targets(self, gatewayIdentifier, **kwargs):
        return {"items": self.targets.get(gatewayIdentifier, [])}

    def list_api_key_credential_providers(self, **kwargs):
        return {"credentialProviders": self.api_key_providers}

    def list_oauth2_credential_providers(self, **kwargs):
        return {"credentialProviders": self.oauth_providers}

    def list_agent_runtimes(self, **kwargs):
        return {"agentRuntimes": []}

    # --- deletes --------------------------------------------------------------
    def delete_gateway_target(self, **kwargs):
        return self._record("delete_gateway_target", **kwargs)

    def delete_gateway(self, **kwargs):
        return self._record("delete_gateway", **kwargs)

    def delete_api_key_credential_provider(self, **kwargs):
        return self._record("delete_api_key_credential_provider", **kwargs)

    def delete_oauth2_credential_provider(self, **kwargs):
        return self._record("delete_oauth2_credential_provider", **kwargs)


class StubRegistryControl:
    def list_registries(self, **kwargs):
        return {"registries": []}


class StubCloudFormation(_Calls):
    """cloudformation client stub for the EC2-stack and memory-stack
    teardown targets."""

    def __init__(self, *, exists=True):
        super().__init__()
        self.exists = exists
        self.waiters: list[tuple[str, dict]] = []

    def describe_stacks(self, **kwargs):
        self.calls.append(("describe_stacks", kwargs))
        if not self.exists:
            raise Exception("ValidationError: Stack does not exist")
        return {"Stacks": [{"StackName": kwargs["StackName"]}]}

    def delete_stack(self, **kwargs):
        return self._record("delete_stack", **kwargs)

    def get_waiter(self, name):
        self.calls.append(("get_waiter", {"name": name}))

        class _Waiter:
            def wait(_self, **kwargs):
                self.waiters.append((name, kwargs))

        return _Waiter()


class _Paginator:
    def __init__(self, pages):
        self._pages = pages

    def paginate(self, **kwargs):
        yield from self._pages


class StubIam(_Calls):
    def __init__(self, roles: dict[str, list[dict]] | None = None, inline: dict | None = None,
                 attached: dict | None = None):
        super().__init__()
        self.roles = roles or {}  # name -> tags
        self.inline = inline or {}  # name -> inline policy names
        self.attached = attached or {}  # name -> managed policy ARNs

    def get_paginator(self, op):
        assert op == "list_roles"
        names = sorted(self.roles)
        # Two pages, to prove the walk is paginated rather than first-page-only.
        half = max(1, len(names) // 2)
        pages = [{"Roles": [{"RoleName": n} for n in names[:half]]}]
        if names[half:]:
            pages.append({"Roles": [{"RoleName": n} for n in names[half:]]})
        return _Paginator(pages)

    def list_role_tags(self, RoleName):
        self.calls.append(("list_role_tags", {"RoleName": RoleName}))
        return {"Tags": self.roles[RoleName]}

    def get_role(self, RoleName):
        raise Exception("NoSuchEntity")

    def list_role_policies(self, RoleName):
        self.calls.append(("list_role_policies", {"RoleName": RoleName}))
        return {"PolicyNames": self.inline.get(RoleName, [])}

    def delete_role_policy(self, **kwargs):
        return self._record("delete_role_policy", **kwargs)

    def list_attached_role_policies(self, RoleName):
        self.calls.append(("list_attached_role_policies", {"RoleName": RoleName}))
        return {"AttachedPolicies": [{"PolicyArn": a} for a in self.attached.get(RoleName, [])]}

    def detach_role_policy(self, **kwargs):
        return self._record("detach_role_policy", **kwargs)

    def delete_role(self, **kwargs):
        return self._record("delete_role", **kwargs)


def _wire(monkeypatch, control, iam, registry=None, cloudformation=None, memory_exists=False,
          logs=None):
    clients = {
        "bedrock-agentcore-control": control,
        "agent-registry-control": registry or StubRegistryControl(),
        "iam": iam,
    }
    if cloudformation is not None:
        clients["cloudformation"] = cloudformation
    if logs is not None:
        clients["logs"] = logs

    def get_stack_outputs(region, name=None):
        if name == teardown.mb.memory_stack_name() and not memory_exists:
            raise Exception("ValidationError: Stack does not exist")
        return {"ArtifactsBucketName": "b"}

    monkeypatch.setattr(teardown.bs, "_client", lambda service, region: clients[service])
    monkeypatch.setattr(teardown.bs, "get_stack_outputs", get_stack_outputs)
    monkeypatch.setattr(teardown.time, "sleep", lambda _s: None)


@pytest.fixture
def env_t1(monkeypatch):
    """A named environment owning its domain: what `main()` and every stack deletion
    require. The default environment's stacks are frozen and refused."""
    from app.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "env_name", "t1")
    monkeypatch.delenv("LAUNCHPAD_CDK_CONTEXT", raising=False)


@pytest.fixture(autouse=True)
def _clear_ec2_stack_env(monkeypatch):
    """Deterministic default: no test discovers the EC2-stack target unless it opts in."""
    monkeypatch.delenv(teardown.EC2_STACK_NAME_ENV, raising=False)


def _populated_account() -> tuple[StubControl, StubIam]:
    control = StubControl(
        gateways=[
            {"gatewayId": OTHER_GW_ID, "name": "someone-else-gw"},
            {"gatewayId": KB_GW_ID, "name": KB_GATEWAY},
            {"gatewayId": GW_ID, "name": GATEWAY},
            # the default environment's gateway: the same base name, no suffix
            {"gatewayId": "gw-bare-0004", "name": teardown.GATEWAY_NAME},
        ],
        targets={
            GW_ID: [
                {"targetId": "t-hr", "name": "hr-database"},
                {"targetId": "t-orders", "name": "orders-api"},
            ],
            KB_GW_ID: [{"targetId": "t-kb", "name": "product-docs-abc1234567"}],
            OTHER_GW_ID: [{"targetId": "t-other", "name": "theirs"}],
        },
        api_key_providers=[
            {"name": "someone-else-key", "credentialProviderArn": "arn:other-key"},
            {"name": "launchpad-some-api-key", "credentialProviderArn": "arn:lp-key"},
        ],
        oauth_providers=[
            {"name": M2M_PROVIDER, "credentialProviderArn": "arn:m2m"},
            {"name": teardown.GATEWAY_M2M_PROVIDER_NAME, "credentialProviderArn": "arn:bare"},
            {"name": "someone-else-oauth", "credentialProviderArn": "arn:other-oauth"},
        ],
    )
    iam = StubIam(
        roles={
            ORPHAN_ROLE: [{"Key": teardown.agent_iam.MANAGED_TAG_KEY, "Value": "foo-uuid"},
                          {"Key": teardown.ENV_TAG_KEY, "Value": ENV}],
            # a per-agent role without the environment tag: not this environment's
            "launchpad-agent-bare-87654321": [
                {"Key": teardown.agent_iam.MANAGED_TAG_KEY, "Value": "bare-uuid"}],
            "launchpad-agent-untagged": [],
            SHARED_ROLE: [{"Key": "aws:cloudformation:stack-name", "Value": "launchpad-base"}],
            "other-role": [{"Key": teardown.agent_iam.MANAGED_TAG_KEY, "Value": "x"}],
        }
    )
    return control, iam


def test_collect_targets_discovers_gateway_layer_dependents_first(monkeypatch):
    control, iam = _populated_account()
    _wire(monkeypatch, control, iam)

    targets = teardown.collect_targets("us-west-2")
    kinds = [kind for kind, _, _ in targets]
    ids = [ident for _, ident, _ in targets]

    # Exactly 3 targets, 2 gateways, 1 provider, 1 agent role — plus the stack. No API-key
    # credential provider is ever a target: the platform creates none for the gateway.
    assert kinds == [
        "gateway-target",
        "gateway-target",
        "gateway-target",
        "gateway",
        "gateway",
        "oauth2-provider",
        "agent-role",
        "cdk-stack",
    ]
    assert ids[:3] == [f"{GW_ID}/t-hr", f"{GW_ID}/t-orders", f"{KB_GW_ID}/t-kb"]
    assert ids[3:5] == [GW_ID, KB_GW_ID]
    assert ids[5:7] == [
        M2M_PROVIDER,
        ORPHAN_ROLE,
    ]
    assert control.ops("list_api_key_credential_providers") == []

    # Every target precedes its own gateway; the gateway layer precedes the stack.
    for gateway_id in (GW_ID, KB_GW_ID):
        last_target = max(i for i, t in enumerate(ids) if t.startswith(f"{gateway_id}/"))
        assert last_target < ids.index(gateway_id) < kinds.index("cdk-stack")

    # Nothing we did not create.
    joined = " ".join(ids)
    for stranger in (OTHER_GW_ID, "t-other", "someone-else", "untagged", SHARED_ROLE, "other-role",
                     "launchpad-some-api-key"):
        assert stranger not in joined
    # ...and nothing of the default environment: its gateway, its provider and its
    # per-agent role carry the same base names without the suffix / without the env tag
    assert "gw-bare-0004" not in joined and "launchpad-agent-bare-87654321" not in joined
    assert teardown.GATEWAY_M2M_PROVIDER_NAME not in ids
    # The shared stack role was excluded before a tag lookup was even attempted.
    tagged = [kw["RoleName"] for kw in iam.ops("list_role_tags")]
    assert SHARED_ROLE not in tagged and "other-role" not in tagged


def test_collect_targets_without_gateway_layer_is_just_the_stack(monkeypatch):
    """Registry has no AWS footprint; with the memory stack not (yet) deployed
    either, there is nothing beyond the base stack to discover."""
    control = StubControl()
    _wire(monkeypatch, control, StubIam())
    targets = teardown.collect_targets("us-west-2")
    assert targets == [
        ("cdk-stack", BASE_STACK, "cloudformation stack + all resources"),
    ]


def test_collect_targets_orders_memory_stack_before_base_stack_when_it_exists(monkeypatch):
    """The memory stack imports launchpad-base's exports, so it must be
    discovered (and therefore deleted) before the base stack."""
    _wire(monkeypatch, StubControl(), StubIam(), memory_exists=True)
    targets = teardown.collect_targets("cn-northwest-1")
    assert targets == [
        (
            "cdk-stack",
            MEMORY_STACK,
            "memory substrate stack (OpenSearch domain, queue, Lambda)",
        ),
        ("cdk-stack", BASE_STACK, "cloudformation stack + all resources"),
    ]


def test_collect_targets_full_reverse_order_ec2_then_memory_then_base(monkeypatch):
    """Full creation-order reversal: the EC2 control-plane stack,
    then the memory stack, then the base stack — each depends on (or is used
    by) the one after it, so each must be torn down before it."""
    monkeypatch.setenv(teardown.EC2_STACK_NAME_ENV, "launchpad-cn-ec2-t1")
    cfn = StubCloudFormation(exists=True)
    _wire(monkeypatch, StubControl(), StubIam(), cloudformation=cfn, memory_exists=True)

    targets = teardown.collect_targets("cn-northwest-1")

    assert targets == [
        ("ec2-stack", "launchpad-cn-ec2-t1", "control-plane EC2 CloudFormation stack"),
        (
            "cdk-stack",
            MEMORY_STACK,
            "memory substrate stack (OpenSearch domain, queue, Lambda)",
        ),
        ("cdk-stack", BASE_STACK, "cloudformation stack + all resources"),
    ]


def test_collect_targets_orders_ec2_stack_before_cdk_stack_when_env_set(monkeypatch):
    """the CN control-plane EC2 stack is the thing *using* the base stack's
    resources, so it must be discovered (and therefore deleted) before it."""
    monkeypatch.setenv(teardown.EC2_STACK_NAME_ENV, "launchpad-cn-ec2-t1")
    cfn = StubCloudFormation(exists=True)
    _wire(monkeypatch, StubControl(), StubIam(), cloudformation=cfn)

    targets = teardown.collect_targets("cn-northwest-1")

    assert targets == [
        ("ec2-stack", "launchpad-cn-ec2-t1", "control-plane EC2 CloudFormation stack"),
        ("cdk-stack", BASE_STACK, "cloudformation stack + all resources"),
    ]
    assert cfn.ops("describe_stacks") == [{"StackName": "launchpad-cn-ec2-t1"}]


def test_collect_targets_skips_ec2_stack_when_env_unset(monkeypatch):
    _wire(monkeypatch, StubControl(), StubIam())
    targets = teardown.collect_targets("cn-northwest-1")
    assert targets == [
        ("cdk-stack", BASE_STACK, "cloudformation stack + all resources"),
    ]


def test_collect_targets_skips_ec2_stack_when_env_set_but_stack_is_gone(monkeypatch):
    """Best-effort discovery: a stale env var naming an already-deleted stack
    must not blow up collect_targets."""
    monkeypatch.setenv(teardown.EC2_STACK_NAME_ENV, "launchpad-cn-ec2-t1")
    cfn = StubCloudFormation(exists=False)
    _wire(monkeypatch, StubControl(), StubIam(), cloudformation=cfn)
    targets = teardown.collect_targets("cn-northwest-1")
    assert targets == [
        ("cdk-stack", BASE_STACK, "cloudformation stack + all resources"),
    ]


def test_delete_ec2_stack_calls_cloudformation_delete_stack(monkeypatch):
    cfn = StubCloudFormation()
    _wire(monkeypatch, StubControl(), StubIam(), cloudformation=cfn)
    teardown.delete_target("ec2-stack", "launchpad-cn-ec2-t1", "cn-northwest-1")
    assert cfn.ops("delete_stack") == [{"StackName": "launchpad-cn-ec2-t1"}]
    assert cfn.waiters == [("stack_delete_complete", {
        "StackName": "launchpad-cn-ec2-t1",
        "WaiterConfig": teardown.HOST_STACK_DELETE_WAITER_CONFIG})]


def test_delete_memory_stack_deletes_via_cloudformation_and_waits(env_t1, monkeypatch):
    """The memory stack is deleted via the raw CloudFormation API (not
    `cdk destroy`) and *waited on* to completion before teardown is allowed to
    touch the base stack — launchpad-base's deletion would otherwise race a
    memory-stack delete CloudFormation still considers in-flight."""
    cfn = StubCloudFormation()
    _wire(monkeypatch, StubControl(), StubIam(), cloudformation=cfn)
    teardown.delete_target("cdk-stack", "launchpad-memory-t1", "cn-northwest-1")
    assert cfn.ops("delete_stack") == [{"StackName": "launchpad-memory-t1"}]
    assert cfn.waiters == [
        (
            "stack_delete_complete",
            {
                "StackName": "launchpad-memory-t1",
                "WaiterConfig": teardown.MEMORY_STACK_DELETE_WAITER_CONFIG,
            },
        )
    ]


def test_delete_base_stack_uses_cdk_destroy_with_the_stack_name(env_t1, monkeypatch):
    """The base stack keeps the `cdk destroy` path (its removal policies, e.g.
    S3 auto-empty, are CloudFormation custom resources either way) —
    passed the stack name explicitly, since the CDK app holds two stacks."""
    calls = []
    monkeypatch.setattr(
        teardown.subprocess, "run", lambda *a, **kw: calls.append((a, kw))
    )
    _wire(monkeypatch, StubControl(), StubIam())
    teardown.delete_target("cdk-stack", "launchpad-base-t1", "cn-northwest-1")
    (args, kwargs) = calls[0]
    assert args[0] == [
        "uv", "run", "cdk", "destroy", "launchpad-base-t1", "--force",
        "--context", "env_name=t1",
    ]
    assert kwargs["cwd"] == teardown.REPO_ROOT / "infra" and kwargs["check"] is True


def test_delete_gateway_target_uses_gateway_and_target_ids(monkeypatch):
    control = StubControl()
    _wire(monkeypatch, control, StubIam())
    teardown.delete_target("gateway-target", f"{GW_ID}/t-hr", "us-west-2")
    assert control.ops("delete_gateway_target") == [
        {"gatewayIdentifier": GW_ID, "targetId": "t-hr"}
    ]


def test_delete_gateway_waits_for_targets_then_deletes(monkeypatch):
    listings = iter([[{"targetId": "t-hr", "status": "DELETING"}], []])
    control = StubControl()
    control.list_gateway_targets = lambda **kw: {"items": next(listings)}
    _wire(monkeypatch, control, StubIam())

    teardown.delete_target("gateway", GW_ID, "us-west-2")

    assert control.ops("delete_gateway") == [{"gatewayIdentifier": GW_ID}]


def test_delete_gateway_retries_on_conflict_then_gives_up(monkeypatch):
    class Conflict(Exception):
        pass

    Conflict.__name__ = "ConflictException"
    control = StubControl()
    attempts: list[str] = []

    def delete_gateway(**kwargs):
        attempts.append(kwargs["gatewayIdentifier"])
        raise Conflict("gateway has targets")

    control.delete_gateway = delete_gateway
    _wire(monkeypatch, control, StubIam())
    with pytest.raises(Conflict):
        teardown.delete_target("gateway", GW_ID, "us-west-2")
    assert len(attempts) == teardown.GATEWAY_DELETE_ATTEMPTS


def test_delete_gateway_does_not_retry_other_errors(monkeypatch):
    control = StubControl()

    def delete_gateway(**kwargs):
        raise RuntimeError("AccessDeniedException")

    control.delete_gateway = delete_gateway
    _wire(monkeypatch, control, StubIam())
    with pytest.raises(RuntimeError):
        teardown.delete_target("gateway", GW_ID, "us-west-2")


def test_delete_credential_providers_by_name(monkeypatch):
    control = StubControl()
    _wire(monkeypatch, control, StubIam())
    teardown.delete_target("oauth2-provider", M2M_PROVIDER, "us-west-2")
    # an API-key provider is not a kind this script deletes
    teardown.delete_target("api-key-provider", "launchpad-some-api-key", "us-west-2")
    assert control.ops("delete_api_key_credential_provider") == []
    assert control.ops("delete_oauth2_credential_provider") == [
        {"name": M2M_PROVIDER}
    ]


def test_delete_agent_role_removes_inline_policies_first(monkeypatch):
    iam = StubIam(inline={ORPHAN_ROLE: ["fs", "gateway"]})
    _wire(monkeypatch, StubControl(), iam)
    teardown.delete_target("agent-role", ORPHAN_ROLE, "us-west-2")
    ops = [op for op, _ in iam.calls]
    assert ops == [
        "list_role_policies", "delete_role_policy", "delete_role_policy",
        "list_attached_role_policies",   # managed attachments are detached too
        "delete_role",
    ]
    assert iam.ops("delete_role_policy") == [
        {"RoleName": ORPHAN_ROLE, "PolicyName": "fs"},
        {"RoleName": ORPHAN_ROLE, "PolicyName": "gateway"},
    ]
    assert iam.ops("delete_role") == [{"RoleName": ORPHAN_ROLE}]


def test_scope_constants_match_the_services_that_create_the_resources():
    from app.services import agent_iam, gateway_bootstrap

    # the KB connector gateway name is pinned locally: nothing in the CN build creates one
    assert teardown.GATEWAY_NAMES == (gateway_bootstrap.GATEWAY_NAME, "launchpad-kb-gw")
    assert teardown.GATEWAY_M2M_PROVIDER_NAME == gateway_bootstrap.GATEWAY_M2M_PROVIDER_NAME
    assert teardown.PROVIDER_NAMES == (gateway_bootstrap.GATEWAY_M2M_PROVIDER_NAME,)
    assert SHARED_ROLE.startswith(agent_iam._ROLE_PREFIX)  # why the tag is load-bearing
    assert SHARED_ROLE == teardown.EXECUTION_ROLE_BASE



# ─── the evaluation worker Runtime ──────────────────────────────────────

def _runtimes(*names: str) -> list[dict]:
    return [{"agentRuntimeId": f"rt-{i}", "agentRuntimeName": n} for i, n in enumerate(names)]


def _runtime_targets(targets) -> list[str]:
    return [i for k, i, _d in targets if k == "agent-runtime"]


def test_eval_worker_runtime_pattern_is_the_exact_sanitize_runtime_name_shape(monkeypatch):
    """`^<runtime_name_base(preset name)>_[0-9a-f]{6}$`, env resolved at call time, and
    exactly what `zip_runtime.sanitize_runtime_name` produces for the preset."""
    from app.deployer.zip_runtime import sanitize_runtime_name
    from app.system_agents.presets import EVAL_WORKER_BASE_NAME

    monkeypatch.setattr(teardown.naming, "current_env_name", lambda: "t1")
    pattern = teardown.eval_worker_runtime_pattern()
    assert pattern.pattern == r"^launchpad_eval_worker_t1_[0-9a-f]{6}$"
    assert pattern == teardown.agent_iam.runtime_name_pattern("launchpad-eval-worker-t1")
    assert pattern.match(sanitize_runtime_name(f"{EVAL_WORKER_BASE_NAME}-t1"))
    assert teardown.agent_iam.RUNTIME_SUFFIX_HEX_LEN == 6
    # no environment name, no pattern: the bare base is the default environment's worker
    monkeypatch.setattr(teardown.naming, "current_env_name", lambda: "")
    with pytest.raises(ValueError, match="env_name is required"):
        teardown.eval_worker_runtime_pattern()


def test_collect_targets_includes_this_environments_eval_worker_runtime(monkeypatch):
    control, iam = _populated_account()
    runtimes = [
        {"agentRuntimeId": "w-1", "agentRuntimeName": "launchpad_eval_worker_t1_abc123"},
        {"agentRuntimeId": "o-1", "agentRuntimeName": "support_bot_abc123"},
        {"agentRuntimeId": "w-2", "agentRuntimeName": "launchpad_eval_worker_t1_def456"},
    ]
    control.list_agent_runtimes = lambda **kwargs: {"agentRuntimes": runtimes}
    _wire(monkeypatch, control, iam)
    targets = teardown.collect_targets("us-west-2")
    kinds = [k for k, _i, _d in targets]
    assert [(k, i) for k, i, _d in targets if k == "agent-runtime"] == [
        ("agent-runtime", "w-1"), ("agent-runtime", "w-2")]
    # after the gateway layer, before the per-agent roles (the worker's own is one of them)
    assert kinds.index("oauth2-provider") < kinds.index("agent-runtime") < kinds.index("agent-role")
    assert "o-1" not in [i for _k, i, _d in targets]  # another agent's runtime is not ours


# the unsuffixed environment's base `launchpad_eval_worker` is a strict prefix of
# every suffixed environment's base (`launchpad_eval_worker_ab`), so a `startswith` selector
# would take another environment's worker `launchpad_eval_worker_ab_12cdef` with the unsuffixed one.
# The account below holds one worker per environment plus
# look-alikes; each environment's teardown must select exactly its own.
_CROSS_ENV_RUNTIMES = (
    "launchpad_eval_worker_ab12cd",      # default environment's worker
    "launchpad_eval_worker_ab_12cdef",   # another environment's worker (base `…_ab`)
    "launchpad_eval_worker_abx_ffffff",  # another env (`abx`) — a prefix of neither
    "launchpad_eval_worker_ab_12cdef_",  # trailing garbage: not the shape
    "launchpad_eval_worker_ab_12cde",    # 5 hex: not the shape
    "launchpad_eval_worker_ab_12CDEF",   # upper-case hex: not what uuid4().hex produces
    "launchpad_eval_worker_ab_g1h2i3",   # not hex
    "launchpad_eval_worker_abc1234",     # 7 hex
    "launchpad_eval_worker",             # bare base
    "xlaunchpad_eval_worker_ab12cd",     # not anchored at the start
)


def test_the_unsuffixed_environments_eval_worker_is_never_selected(monkeypatch):
    """`launchpad_eval_worker_ab12cd` is the unsuffixed environment's worker. No
    named environment's selector matches it, and without a name there is no selector."""
    control, iam = _populated_account()
    runtimes = _runtimes(*_CROSS_ENV_RUNTIMES)
    control.list_agent_runtimes = lambda **kwargs: {"agentRuntimes": runtimes}
    _wire(monkeypatch, control, iam)
    for env_name in ("ab", "abx", "ab1"):
        monkeypatch.setattr(teardown.naming, "current_env_name", lambda e=env_name: e)
        selected = _runtime_targets(teardown._eval_worker_targets(control))
        names = {r["agentRuntimeId"]: r["agentRuntimeName"] for r in runtimes}
        assert "launchpad_eval_worker_ab12cd" not in [names[i] for i in selected]
    monkeypatch.setattr(teardown.naming, "current_env_name", lambda: "")
    with pytest.raises(ValueError, match="env_name is required"):
        teardown._eval_worker_targets(control)


def test_suffixed_environment_teardown_selects_only_its_own_eval_worker(monkeypatch):
    monkeypatch.setattr(teardown.naming, "current_env_name", lambda: "ab")
    control, iam = _populated_account()
    runtimes = _runtimes(*_CROSS_ENV_RUNTIMES)
    control.list_agent_runtimes = lambda **kwargs: {"agentRuntimes": runtimes}
    _wire(monkeypatch, control, iam)
    selected = _runtime_targets(teardown.collect_targets("cn-northwest-1"))
    names = {r["agentRuntimeId"]: r["agentRuntimeName"] for r in runtimes}
    assert [names[i] for i in selected] == ["launchpad_eval_worker_ab_12cdef"]


def test_teardown_has_no_prefix_based_runtime_or_name_selector():
    """Every selector matches an exact name, an exact shape, or a scoping tag — a bare
    `startswith` on an env-suffixable base is a leak across environments. The `startswith`
    calls left are pre-filters of sweeps that are additionally gated by tags: the
    per-agent IAM roles (`launchpad:agent-id` + `launchpad:env`; the fixed
    `launchpad-agent-` prefix is not env-suffixed — the env goes last in the role name)
    and the code-evaluator functions, roles and log groups (`launchpad-evalfn-`, whose
    names carry no environment at all: `launchpad:managed` + `launchpad:env`, checked by
    `owns_eval_resource` and again before every delete)."""
    import re

    source = SCRIPT.read_text()
    starts = re.findall(r"^\s*if (?:not )?name\.startswith\((.+)\):", source, re.M)
    assert sorted(starts) == [
        "EVAL_FUNCTION_PREFIX", "EXECUTION_ROLE_BASE", "agent_iam._ROLE_PREFIX"]
    assert "eval_worker_runtime_prefix" not in source


def test_delete_agent_runtime_deletes_and_tolerates_a_gone_runtime(monkeypatch):
    class _Exceptions:
        class ResourceNotFoundException(Exception):
            pass

    class _Control(_Calls):
        exceptions = _Exceptions()

        def delete_agent_runtime(self, **kwargs):
            self._record("delete_agent_runtime", **kwargs)
            if kwargs["agentRuntimeId"] == "gone":
                raise self.exceptions.ResourceNotFoundException()
            return {}

    control = _Control()
    monkeypatch.setattr(teardown.bs, "_client", lambda service, _region: control)
    teardown.delete_target("agent-runtime", "w-1", "cn-northwest-1")
    teardown.delete_target("agent-runtime", "gone", "cn-northwest-1")
    assert control.ops("delete_agent_runtime") == [{"agentRuntimeId": "w-1"},
                                                   {"agentRuntimeId": "gone"}]


# ── runtime log groups go with each runtime the script deletes ───────────────


def test_collect_targets_puts_a_log_group_target_right_after_each_runtime(monkeypatch):
    control, iam = _populated_account()
    runtimes = [
        {"agentRuntimeId": "w-1", "agentRuntimeName": "launchpad_eval_worker_t1_abc123"},
        {"agentRuntimeId": "o-1", "agentRuntimeName": "support_bot_abc123"},
        {"agentRuntimeId": "w-2", "agentRuntimeName": "launchpad_eval_worker_t1_def456"},
    ]
    control.list_agent_runtimes = lambda **kwargs: {"agentRuntimes": runtimes}
    _wire(monkeypatch, control, iam)
    targets = teardown.collect_targets("us-west-2")
    kinds = ("agent-runtime", teardown.LOG_GROUPS_KIND)
    runtime_ish = [(k, i) for k, i, _d in targets if k in kinds]
    assert runtime_ish == [
        ("agent-runtime", "w-1"), (teardown.LOG_GROUPS_KIND, "w-1"),
        ("agent-runtime", "w-2"), (teardown.LOG_GROUPS_KIND, "w-2"),
    ]
    desc = next(d for k, i, d in targets if k == teardown.LOG_GROUPS_KIND and i == "w-1")
    assert desc.startswith("runtime log groups /aws/bedrock-agentcore/runtimes/w-1-*")
    assert "settle re-check at +10/30/60 s" in desc
    assert "o-1" not in [i for _k, i, _d in targets]


def test_with_log_groups_follows_runtimes_and_leaves_other_kinds_alone():
    out = teardown.with_log_groups([
        ("agent-role", "r", "role"),
        ("agent-runtime", "s-1", "arn"),
        ("cdk-stack", "launchpad-base", "stack"),
    ])
    assert [(k, i) for k, i, _d in out] == [
        ("agent-role", "r"), ("agent-runtime", "s-1"), (teardown.LOG_GROUPS_KIND, "s-1"),
        ("cdk-stack", "launchpad-base"),
    ]


class _StubLogs(_Calls):
    """CloudWatch Logs: ``groups`` under the prefix; ``reappear`` come back (a trailing
    flush) on the describe index given, once."""

    def __init__(self, groups, *, reappear=None, reappear_on_describe=None):
        super().__init__()
        self.groups = list(groups)
        self.reappear = list(reappear or [])
        self.reappear_on_describe = reappear_on_describe
        self.describes = 0

    def describe_log_groups(self, logGroupNamePrefix, nextToken=None):
        self.describes += 1
        if self.describes == self.reappear_on_describe:
            self.groups.extend(self.reappear)
            self.reappear = []
        return {"logGroups": [{"logGroupName": g} for g in sorted(self.groups)
                              if g.startswith(logGroupNamePrefix)]}

    def delete_log_group(self, logGroupName):
        self._record("delete_log_group", logGroupName=logGroupName)
        self.groups.remove(logGroupName)


class _GoneControl(_Calls):
    """GetAgentRuntime: DELETING for ``deleting_polls`` calls, then ResourceNotFound."""

    class exceptions:
        class ResourceNotFoundException(Exception):
            pass

    def __init__(self, deleting_polls=0):
        super().__init__()
        self.deleting_polls = deleting_polls

    def get_agent_runtime(self, agentRuntimeId):
        self._record("get_agent_runtime", agentRuntimeId=agentRuntimeId)
        if len(self.ops("get_agent_runtime")) <= self.deleting_polls:
            return {"agentRuntimeId": agentRuntimeId, "status": "DELETING"}
        raise self.exceptions.ResourceNotFoundException("ResourceNotFoundException")


def test_delete_runtime_log_groups_waits_for_the_runtime_deletes_and_settles(monkeypatch, capsys):
    """The runtime is DELETING for two polls; its group is deleted, re-created by the
    trailing flush before the +10 s check and deleted again; +30/+60 s find nothing."""
    control = _GoneControl(deleting_polls=2)
    group = "/aws/bedrock-agentcore/runtimes/w-1-DEFAULT"
    logs = _StubLogs([group, "/aws/bedrock-agentcore/runtimes/w-12-DEFAULT"],
                     reappear=[group], reappear_on_describe=2)
    clients = {"bedrock-agentcore-control": control, "logs": logs}
    monkeypatch.setattr(teardown.bs, "_client", lambda service, _region: clients[service])
    slept: list[float] = []
    monkeypatch.setattr(teardown.time, "sleep", slept.append)

    teardown.delete_target(teardown.LOG_GROUPS_KIND, "w-1", "cn-northwest-1")

    assert len(control.ops("get_agent_runtime")) == 3  # DELETING ×2, then gone
    assert [kw["logGroupName"] for kw in logs.ops("delete_log_group")] == [group, group]
    assert "/aws/bedrock-agentcore/runtimes/w-12-DEFAULT" in logs.groups  # a longer id: not ours
    # two runtime-gone polls (3 s) then the settle schedule +10/+30/+60 s
    assert slept == [3, 3, 10, 20, 30]
    assert logs.describes == 4
    out = capsys.readouterr().out
    assert "settle check +10 s: 1 re-created" in out
    assert "1 log group(s) deleted · settle: 3 check(s) · 1 re-created and deleted again" in out


def test_delete_runtime_log_groups_stops_early_and_never_raises(monkeypatch, capsys):
    control = _GoneControl()
    logs = _StubLogs(["/aws/bedrock-agentcore/runtimes/w-1-DEFAULT"])
    clients = {"bedrock-agentcore-control": control, "logs": logs}
    monkeypatch.setattr(teardown.bs, "_client", lambda service, _region: clients[service])
    slept: list[float] = []
    monkeypatch.setattr(teardown.time, "sleep", slept.append)

    teardown.delete_target(teardown.LOG_GROUPS_KIND, "w-1", "cn-northwest-1")

    assert len(logs.ops("delete_log_group")) == 1 and slept == [10, 20] and logs.describes == 3
    assert "stopped early (two consecutive empty checks)" in capsys.readouterr().out


# ─── the policy decisions log group ─────────────────────────────────────────────────────


class StubLogs:
    def __init__(self, groups):
        self.groups = list(groups)
        self.deleted: list[str] = []

        class _Exc:
            class ResourceNotFoundException(Exception):
                pass

        self.exceptions = _Exc

    def describe_log_groups(self, logGroupNamePrefix, limit=50):  # noqa: N803
        return {"logGroups": [{"logGroupName": g} for g in self.groups
                              if g.startswith(logGroupNamePrefix)]}

    def delete_log_group(self, logGroupName):  # noqa: N803
        if logGroupName not in self.groups:
            raise self.exceptions.ResourceNotFoundException()
        self.groups.remove(logGroupName)
        self.deleted.append(logGroupName)


def test_collect_targets_includes_this_environments_policy_log_group(monkeypatch):
    """The `policy` bootstrap stage's CloudWatch group belongs to no stack, so the teardown
    lists it — after the agent roles, before the stacks — and only this environment's."""
    control, iam = _populated_account()
    logs = StubLogs(["/launchpad/policy/decisions", "/launchpad/policy/decisions-t1"])
    _wire(monkeypatch, control, iam, logs=logs)
    targets = teardown.collect_targets("us-west-2")
    kinds = [k for k, _i, _d in targets]
    assert kinds.count(teardown.POLICY_LOG_GROUP_KIND) == 1
    idx = kinds.index(teardown.POLICY_LOG_GROUP_KIND)
    assert kinds.index("agent-role") < idx < kinds.index("cdk-stack")
    # this environment's group; the unsuffixed one is the default environment's and stays
    assert targets[idx][1] == "/launchpad/policy/decisions-t1"
    assert targets[idx][2] == "policy decisions log group (audit sink)"
    teardown.delete_target(teardown.POLICY_LOG_GROUP_KIND, targets[idx][1], "us-west-2")
    assert logs.deleted == ["/launchpad/policy/decisions-t1"]
    # a second delete of a gone group is tolerated (best-effort teardown)
    teardown.delete_target(teardown.POLICY_LOG_GROUP_KIND, "/launchpad/policy/decisions-t1",
                           "us-west-2")


def test_collect_targets_skips_the_policy_log_group_when_absent_or_undiscoverable(monkeypatch):
    control, iam = _populated_account()
    # only the unsuffixed and another environment's groups exist
    _wire(monkeypatch, control, iam,
          logs=StubLogs(["/launchpad/policy/decisions", "/launchpad/policy/decisions-t2"]))
    kinds = [k for k, _i, _d in teardown.collect_targets("us-west-2")]
    assert teardown.POLICY_LOG_GROUP_KIND not in kinds
    # no logs client at all (the other tests' wiring): discovery is best-effort
    _wire(monkeypatch, control, iam)
    kinds = [k for k, _i, _d in teardown.collect_targets("us-west-2")]
    assert teardown.POLICY_LOG_GROUP_KIND not in kinds


# ─── per-agent roles: which role is a target, and how one is deleted ─────────
# The stacks retain no IAM role (the base stack ships no REST API, so there is no API
# Gateway CloudWatch role): a role a stack named is never a target.

STACK_ROLE = "launchpad-memory-MemoryExtractorServiceRole9F1-abc"    # goes with the stack
STACK_SHAPED_ROLE = "launchpad-base-t1-SomeApiCloudWatchRoleAB12CD34-QyTgf49LB2q4"
MANAGED_POLICY = "arn:aws-cn:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
REGION = "cn-northwest-1"


def test_a_stack_named_role_is_no_target_and_an_agent_roles_managed_policy_is_detached_first(
    env_t1, monkeypatch
):
    iam = StubIam(
        roles={
            STACK_ROLE: [], STACK_SHAPED_ROLE: [],   # stack-named roles: never a target
            ORPHAN_ROLE: [{"Key": teardown.agent_iam.MANAGED_TAG_KEY, "Value": "foo"},
                          {"Key": teardown.ENV_TAG_KEY, "Value": "t1"}],
        },
        attached={ORPHAN_ROLE: [MANAGED_POLICY]},
    )
    _wire(monkeypatch, StubControl(), iam)
    targets = teardown.collect_targets(REGION)
    # nothing that a stack owns: the only role target is the tagged per-agent one
    assert [i for k, i, _d in targets if "role" in k] == [ORPHAN_ROLE]
    # deletion: managed policy detached before the role goes
    teardown.delete_target("agent-role", ORPHAN_ROLE, REGION)
    assert iam.ops("detach_role_policy") == [
        {"RoleName": ORPHAN_ROLE, "PolicyArn": MANAGED_POLICY}
    ]
    assert iam.ops("delete_role") == [{"RoleName": ORPHAN_ROLE}]
    names = [n for n, _kw in iam.calls]
    assert names.index("detach_role_policy") < names.index("delete_role")


def test_delete_agent_role_still_works_when_nothing_is_attached(monkeypatch):
    iam = StubIam(inline={ORPHAN_ROLE: ["fs"]})
    _wire(monkeypatch, StubControl(), iam)
    teardown.delete_target("agent-role", ORPHAN_ROLE, "us-west-2")
    assert iam.ops("detach_role_policy") == []
    assert iam.ops("delete_role") == [{"RoleName": ORPHAN_ROLE}]


def test_a_protected_host_stack_is_not_deleted_and_the_refusal_says_why(monkeypatch):
    """scripts/deploy_cn.py turns termination protection on for the host stack. Teardown
    neither turns it off nor passes CloudFormation's bare error on."""
    from botocore.exceptions import ClientError

    calls = []

    class Protected:
        def delete_stack(self, StackName):
            calls.append(("delete_stack", StackName))
            raise ClientError({"Error": {"Code": "ValidationError", "Message": (
                f"Stack [{StackName}] cannot be deleted while TerminationProtection is enabled"
            )}}, "DeleteStack")

        def update_termination_protection(self, **kwargs):
            calls.append(("update_termination_protection", kwargs))

    monkeypatch.setattr(teardown.bs, "_client", lambda name, region: Protected())
    with pytest.raises(RuntimeError, match="has termination protection on") as refusal:
        teardown.delete_target("ec2-stack", "launchpad-cn-ec2-t1", "cn-northwest-1")
    assert "host state stack" in str(refusal.value)
    assert calls == [("delete_stack", "launchpad-cn-ec2-t1")]

    class Broken:
        def delete_stack(self, StackName):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "DeleteStack")

    monkeypatch.setattr(teardown.bs, "_client", lambda name, region: Broken())
    with pytest.raises(ClientError):  # any other failure is passed on unchanged
        teardown.delete_target("ec2-stack", "launchpad-cn-ec2-t1", "cn-northwest-1")
