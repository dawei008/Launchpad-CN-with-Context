"""the `EnvName` suffix in the backend and the two scripts.

Two guarantees, mirrored from `infra/tests/test_naming.py`:

1. Without an environment name no name is derived: every entry point of the rule
   refuses, and the settings do not load.
2. With `env_name="t1"`, every fixed `launchpad-*` resource / stack name ends in `-t1`,
   per-agent role names stay inside IAM's 64 characters, and teardown / bootstrap only
   touch the environment they were started for.

Env switching goes through one seam, `app.core.naming.current_env_name`, which every
call site resolves at call time (module attribute, never a bound import).
"""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from pydantic import ValidationError

import app.core.config as config_mod
from app.core import naming
from app.core.config import Settings
from app.services import agent_iam, gateway_bootstrap, identity_providers, workspace_iam
from app.services import bootstrap as bs
from app.services import memory_bootstrap as mb
from app.services import workspace_bootstrap as wb

SCRIPTS = Path(__file__).parents[2] / "scripts"
INFRA_NAMING = Path(__file__).parents[2] / "infra" / "stacks" / "naming.py"
EC2_TEMPLATE = Path(__file__).parents[2] / "infra" / "ec2" / "launchpad-cn-ec2.yaml"


def _load_script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        f"launchpad_{name}_script", SCRIPTS / f"{name}.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def env_t1(monkeypatch):
    monkeypatch.setattr(naming, "current_env_name", lambda: "t1")


@pytest.fixture
def env_unnamed(monkeypatch):
    """The refused case: an empty name would give the unsuffixed names, so nothing may
    be derived from it."""
    monkeypatch.setattr(naming, "current_env_name", lambda: "")


# ── the helper and the setting ──────────────────────────────────────────────


def test_there_is_no_unsuffixed_name(env_unnamed):
    """An empty environment name would return the base unchanged, a name without a
    suffix, so every entry point of the rule refuses it."""
    for refused in (
        lambda: naming.resource_name("launchpad-gw"),
        lambda: naming.suffixed("launchpad-gw", ""),
        lambda: naming.resource_name("launchpad-base", env_name=""),
        lambda: naming.validate_env_name(""),
        lambda: naming.validate_env_name(None),
    ):
        with pytest.raises(ValueError, match="env_name is required"):
            refused()


@pytest.mark.parametrize("frozen", ["default"])
def test_the_frozen_environments_are_refused_by_name(frozen, tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="frozen environment"):
        naming.validate_env_name(frozen)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", tmp_path / "missing.yaml")
    with pytest.raises(ValidationError):
        Settings(env_name=frozen)


def test_resource_name_appends_dash_env_at_the_end_once(env_t1):
    assert naming.resource_name("launchpad-gw") == "launchpad-gw-t1"
    assert naming.resource_name("launchpad-agent-execution-role-cn-northwest-1") == (
        "launchpad-agent-execution-role-cn-northwest-1-t1"
    )
    assert naming.resource_name("launchpad-base", env_name="n2") == "launchpad-base-n2"


@pytest.mark.parametrize("bad", ["T1", "t-1", "t_1", "abcd", "t1 ", "prod"])
def test_env_name_is_validated_in_the_helper_and_in_settings(bad, tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="env_name"):
        naming.validate_env_name(bad)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", tmp_path / "missing.yaml")
    with pytest.raises(ValidationError):
        Settings(env_name=bad)


def test_settings_have_no_default_environment(tmp_path, monkeypatch):
    """Without LAUNCHPAD_ENV_NAME the settings do not load — so the process does not
    start — instead of running under the names without a suffix."""
    monkeypatch.setattr(config_mod, "CONFIG_FILE", tmp_path / "missing.yaml")
    monkeypatch.delenv(naming.ENV_NAME_ENV_VAR, raising=False)
    with pytest.raises(ValidationError, match="env_name"):
        Settings()
    monkeypatch.setenv(naming.ENV_NAME_ENV_VAR, "")
    with pytest.raises(ValidationError, match="env_name"):
        Settings()
    monkeypatch.setenv(naming.ENV_NAME_ENV_VAR, "t1")
    assert Settings().env_name == "t1"
    assert naming.ENV_NAME_ENV_VAR == "LAUNCHPAD_ENV_NAME"
    assert Settings.model_fields["env_name"].is_required()
    # launchpad.yaml may carry it instead of the process environment
    monkeypatch.delenv(naming.ENV_NAME_ENV_VAR)
    (tmp_path / "launchpad.yaml").write_text("env_name: v3\n", encoding="utf-8")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", tmp_path / "launchpad.yaml")
    assert Settings().env_name == "v3"


def test_the_app_is_not_built_without_an_environment_name(tmp_path, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(config_mod, "CONFIG_FILE", tmp_path / "missing.yaml")
    monkeypatch.delenv(naming.ENV_NAME_ENV_VAR, raising=False)
    get_settings.cache_clear()
    try:
        with pytest.raises(ValidationError, match="env_name"):
            get_settings()
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def test_pattern_is_identical_across_the_three_layers():
    """The backend cannot import the CDK app, so the parity is pinned textually: the
    CDK helper's module and the EC2 template must carry this exact regex."""
    assert naming.ENV_NAME_PATTERN == r"^[a-z][a-z0-9]{0,2}$"
    infra_text = INFRA_NAMING.read_text(encoding="utf-8")
    assert f"ENV_NAME_MAX_LEN = {naming.ENV_NAME_MAX_LEN}" in infra_text
    assert 'ENV_NAME_PATTERN = rf"^[a-z][a-z0-9]{{0,{ENV_NAME_MAX_LEN - 1}}}$"' in infra_text
    assert 'AllowedPattern: "^[a-z][a-z0-9]{0,2}$"' in EC2_TEMPLATE.read_text(encoding="utf-8")
    # the frozen names: one set, three copies
    assert naming.FROZEN_ENV_NAMES == {"", "default"}
    assert 'FROZEN_ENV_NAMES = frozenset({"", "default"})' in infra_text


# ── every fixed name goes through the helper ────────────────────────────────

FIXED_NAMES = [
    (bs.base_stack_name, "launchpad-base"),
    (mb.memory_stack_name, "launchpad-memory"),
    (gateway_bootstrap.gateway_name, "launchpad-gw"),
    (gateway_bootstrap.gateway_m2m_provider_name, "launchpad-gw-m2m"),
    (wb.ecr_repo_name, "launchpad-agents"),
    (wb.codebuild_project_name, "launchpad-agent-builder"),
    (naming.default_ecr_repo, "launchpad-agents"),
    (lambda: workspace_iam.regional_role_name(workspace_iam.EXECUTION_ROLE_BASE, "cn-northwest-1"),
     "launchpad-agent-execution-role-cn-northwest-1"),
    (lambda: workspace_iam.regional_role_name(workspace_iam.GATEWAY_ROLE_BASE, "cn-northwest-1"),
     "launchpad-gateway-role-cn-northwest-1"),
    (lambda: workspace_iam.regional_role_name(workspace_iam.CODEBUILD_ROLE_BASE, "cn-northwest-1"),
     "launchpad-codebuild-role-cn-northwest-1"),
    (agent_iam.agent_role_pattern, "role/launchpad-agent-*"),
]


@pytest.mark.parametrize(("resolve", "default"), FIXED_NAMES, ids=[d for _, d in FIXED_NAMES])
def test_no_fixed_name_is_derived_without_an_environment_name(env_unnamed, resolve, default):
    """`default` is the base name, without a suffix. It is never returned."""
    with pytest.raises(ValueError, match="env_name is required"):
        resolve()


@pytest.mark.parametrize(("resolve", "default"), FIXED_NAMES, ids=[d for _, d in FIXED_NAMES])
def test_env_t1_suffixes_every_fixed_name_at_the_end(env_t1, resolve, default):
    got = resolve()
    assert got == f"{default}-t1"
    assert got.count("-t1") == 1
    assert len(got) <= 64 if "role" in default else True


def test_artifacts_bucket_name_matches_the_cdk_shape_with_the_suffix(env_t1):
    class Ctx:
        account_id = "111122223333"
        region = "cn-northwest-1"

    assert wb._artifacts_bucket_name(Ctx()) == "launchpad-artifacts-111122223333-cn-northwest-1-t1"
    assert len(wb._artifacts_bucket_name(Ctx())) <= 63


def test_system_provider_names_follow_the_env(env_t1):
    assert identity_providers.system_provider_names() == {"launchpad-gw-m2m-t1"}


def test_gateway_ensure_function_defaults_to_the_env_name(env_t1):
    """`ensure_gateway` resolves its default name at call time (not at import), so the
    module-level base constant is never used raw."""
    calls = []

    class Control:
        def list_gateways(self, **kw):
            return {"items": [{"gatewayId": "gw-1", "name": "launchpad-gw-t1"}]}

        def get_gateway(self, gatewayIdentifier):
            calls.append(gatewayIdentifier)
            return {"gatewayId": "gw-1", "gatewayArn": "arn", "gatewayUrl": "https://x"}

    gw, created = gateway_bootstrap.ensure_gateway(Control(), role_arn="r", region="cn-northwest-1")
    assert (gw["id"], created, calls) == ("gw-1", False, ["gw-1"])


# ── per-agent roles ─────────────────────────────────────────────────────────


def test_role_name_for_refuses_an_empty_environment(env_unnamed):
    with pytest.raises(ValueError, match="env_name is required"):
        agent_iam.role_name_for("support-bot", "abcdef1234567890")
    with pytest.raises(ValueError, match="env_name is required"):
        agent_iam.role_name_for("support-bot", "abcdef1234567890", env_name="")


def test_role_name_for_env_t1_ends_with_the_suffix_and_fits_iam(env_t1):
    name = agent_iam.role_name_for("support-bot", "abcdef1234567890")
    assert name == "launchpad-agent-support-bot-abcdef12-t1"
    long = agent_iam.role_name_for("x" * 300, "abcdef1234567890")
    assert len(long) == 64 and long.endswith("-abcdef12-t1")
    # explicit env wins over the setting, and the longest env still fits
    longest = agent_iam.role_name_for("x" * 300, "abcdef1234567890", env_name="zzz")
    assert len(longest) == 64 and longest.endswith("-abcdef12-zzz")


def test_ensure_role_always_tags_the_environment(monkeypatch):
    from tests.test_agent_iam_lifecycle import CTX, StubIam, _agent, _spec

    for env_name in ("t1", "v3"):
        monkeypatch.setattr(naming, "current_env_name", lambda e=env_name: e)
        iam = StubIam()
        agent = _agent()
        agent_iam.ensure_role(iam, agent, _spec(), CTX)
        name = agent_iam.role_name_for(agent.name, agent.id)
        assert name.endswith(f"-{env_name}")
        assert {"Key": naming.ENV_TAG_KEY, "Value": env_name} in iam.roles[name]["tags"]


# ── scripts: bootstrap (cdk context) ────────────────────────────────────────


def test_cdk_context_args_never_come_without_an_environment_name(env_t1):
    assert bs.cdk_context_args({}) == ["--context", "env_name=t1"]
    # an empty `env_name=` in the variable is a mismatch, not "the default environment"
    with pytest.raises(RuntimeError, match="env_name=''"):
        bs.cdk_context_args({"LAUNCHPAD_CDK_CONTEXT": "memory_master_arn=arn:x, env_name="})


def test_cdk_context_args_appends_env_name_when_the_variable_lacks_it(env_t1):
    assert bs.cdk_context_args({}) == ["--context", "env_name=t1"]
    assert bs.cdk_context_args({"LAUNCHPAD_CDK_CONTEXT": "memory_master_arn=arn:x"}) == [
        "--context", "memory_master_arn=arn:x", "--context", "env_name=t1",
    ]
    # the EC2 template's own line (env_name=t1 already present) is passed through once
    assert bs.cdk_context_args(
        {"LAUNCHPAD_CDK_CONTEXT": "memory_master_arn=arn:x,env_name=t1"}
    ) == ["--context", "memory_master_arn=arn:x", "--context", "env_name=t1"]


def test_cdk_context_args_refuses_a_mismatch_between_context_and_setting(env_t1):
    with pytest.raises(RuntimeError, match="env_name='t2'.*'t1'"):
        bs.cdk_context_args({"LAUNCHPAD_CDK_CONTEXT": "env_name=t2"})


def test_bootstrap_script_routes_through_the_shared_cdk_context_args(env_t1, monkeypatch):
    script = _load_script("bootstrap")
    monkeypatch.delenv("LAUNCHPAD_CDK_CONTEXT", raising=False)
    assert script.cdk_context_args() == ["--context", "env_name=t1"]
    calls = []
    monkeypatch.setattr(script.subprocess, "run", lambda *a, **kw: calls.append(a[0]))
    script.deploy_cdk()
    assert calls == [["uv", "run", "cdk", "deploy", "--all", "--require-approval", "never",
                      "--context", "env_name=t1"]]


# ── scripts: teardown ───────────────────────────────────────────────────────


def test_teardown_discovers_only_its_own_environment(env_t1, monkeypatch):
    from tests.test_teardown_script import StubControl, StubIam

    teardown = _load_script("teardown")
    monkeypatch.delenv(teardown.EC2_STACK_NAME_ENV, raising=False)
    control = StubControl(
        gateways=[
            {"gatewayId": "gw-default", "name": "launchpad-gw"},
            {"gatewayId": "gw-t1", "name": "launchpad-gw-t1"},
            {"gatewayId": "gw-t2", "name": "launchpad-gw-t2"},
        ],
        targets={"gw-t1": [{"targetId": "t-hr", "name": "hr-database"}]},
        oauth_providers=[
            {"name": "launchpad-gw-m2m", "credentialProviderArn": "arn:d"},
            {"name": "launchpad-gw-m2m-t1", "credentialProviderArn": "arn:t1"},
        ],
    )
    tag = teardown.agent_iam.MANAGED_TAG_KEY
    iam = StubIam(roles={
        "launchpad-agent-foo-12345678": [{"Key": tag, "Value": "foo"}],  # no environment tag
        "launchpad-agent-bar-12345678-t1": [{"Key": tag, "Value": "bar"},
                                            {"Key": naming.ENV_TAG_KEY, "Value": "t1"}],
        "launchpad-agent-baz-12345678-t2": [{"Key": tag, "Value": "baz"},
                                            {"Key": naming.ENV_TAG_KEY, "Value": "t2"}],
    })
    clients = {"bedrock-agentcore-control": control, "iam": iam}
    monkeypatch.setattr(teardown.bs, "_client", lambda service, region: clients[service])

    def get_stack_outputs(region, name=None):
        assert name in (None, "launchpad-memory-t1")  # never the unsuffixed stack
        return {}

    monkeypatch.setattr(teardown.bs, "get_stack_outputs", get_stack_outputs)

    targets = teardown.collect_targets("cn-northwest-1")
    assert targets == [
        ("gateway-target", "gw-t1/t-hr", "launchpad-gw-t1/hr-database"),
        ("gateway", "gw-t1", "gateway launchpad-gw-t1"),
        ("oauth2-provider", "launchpad-gw-m2m-t1", "arn:t1"),
        ("agent-role", "launchpad-agent-bar-12345678-t1",
         f"per-agent execution role ({tag}=bar)"),
        ("cdk-stack", "launchpad-memory-t1",
         "memory substrate stack (OpenSearch domain, queue, Lambda)"),
        ("cdk-stack", "launchpad-base-t1", "cloudformation stack + all resources"),
    ]


def test_teardown_leaves_untagged_and_foreign_roles_alone(env_t1, monkeypatch):
    """A per-agent role without the environment tag belongs to an environment whose names
    carry no suffix; one tagged for another environment is that environment's. Neither is
    this run's."""
    from tests.test_teardown_script import StubControl, StubIam

    teardown = _load_script("teardown")
    monkeypatch.delenv(teardown.EC2_STACK_NAME_ENV, raising=False)
    tag = teardown.agent_iam.MANAGED_TAG_KEY
    iam = StubIam(roles={
        "launchpad-agent-foo-12345678": [{"Key": tag, "Value": "foo"}],
        "launchpad-agent-bar-12345678-t1": [{"Key": tag, "Value": "bar"},
                                            {"Key": naming.ENV_TAG_KEY, "Value": "t1"}],
        "launchpad-agent-baz-12345678-t2": [{"Key": tag, "Value": "baz"},
                                            {"Key": naming.ENV_TAG_KEY, "Value": "t2"}],
    })
    clients = {"bedrock-agentcore-control": StubControl(), "iam": iam}
    monkeypatch.setattr(teardown.bs, "_client", lambda service, region: clients[service])
    monkeypatch.setattr(teardown.bs, "get_stack_outputs", lambda region, name=None: {})
    ids = [ident for _, ident, _ in teardown.collect_targets("cn-northwest-1")]
    assert "launchpad-agent-bar-12345678-t1" in ids
    assert "launchpad-agent-foo-12345678" not in ids
    assert "launchpad-agent-baz-12345678-t2" not in ids
    assert ids[-2:] == ["launchpad-memory-t1", "launchpad-base-t1"]


def test_teardown_destroys_the_base_stack_with_the_same_cdk_context(env_t1, monkeypatch):
    teardown = _load_script("teardown")
    monkeypatch.delenv("LAUNCHPAD_CDK_CONTEXT", raising=False)
    calls = []
    monkeypatch.setattr(teardown.subprocess, "run", lambda *a, **kw: calls.append(a[0]))
    teardown.delete_target("cdk-stack", "launchpad-base-t1", "cn-northwest-1")
    assert calls == [["uv", "run", "cdk", "destroy", "launchpad-base-t1", "--force",
                      "--context", "env_name=t1"]]


def test_teardown_memory_stack_branch_keys_on_the_suffixed_name(env_t1, monkeypatch):
    from tests.test_teardown_script import StubCloudFormation

    teardown = _load_script("teardown")
    cfn = StubCloudFormation()
    monkeypatch.setattr(teardown.bs, "_client", lambda service, region: cfn)
    teardown.delete_target("cdk-stack", "launchpad-memory-t1", "cn-northwest-1")
    assert cfn.ops("delete_stack") == [{"StackName": "launchpad-memory-t1"}]
    assert cfn.waiters and cfn.waiters[0][1]["StackName"] == "launchpad-memory-t1"
