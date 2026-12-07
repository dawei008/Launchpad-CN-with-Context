"""Every environment owns its OpenSearch domain: runtime discovery, CDK and cleanup agree
on `launchpad-memory-domain-<env>`, and there is no shared-domain mode to select."""
from types import SimpleNamespace

import pytest

from app.services import bootstrap, memory_bootstrap


@pytest.fixture
def dedicated(monkeypatch):
    from app.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "env_name", "e2")
    return settings


def test_runtime_names_and_cdk_context_agree(dedicated):
    assert memory_bootstrap.memory_domain_stack_name() == "launchpad-memory-domain-e2"
    assert memory_bootstrap.memory_admin_role_name("cn-northwest-1") == (
        "launchpad-memory-admin-cn-northwest-1-e2"
    )
    # the environment name is always passed; a domain-mode key the variable may still
    # carry is not interpreted (the CDK app does not read it)
    assert bootstrap.cdk_context_args({}) == ["--context", "env_name=e2"]
    assert bootstrap.cdk_context_args({"LAUNCHPAD_CDK_CONTEXT": "env_name=e2"}) == [
        "--context", "env_name=e2",
    ]
    with pytest.raises(RuntimeError, match="env_name"):
        bootstrap.cdk_context_args({"LAUNCHPAD_CDK_CONTEXT": "env_name=t2"})


def test_no_domain_name_without_an_environment(dedicated, monkeypatch):
    """An empty name would name the unsuffixed domain."""
    monkeypatch.setattr(dedicated, "env_name", "")
    with pytest.raises(ValueError, match="env_name is required"):
        memory_bootstrap.memory_domain_stack_name()
    with pytest.raises(ValueError, match="env_name is required"):
        memory_bootstrap.memory_admin_role_name("cn-northwest-1")


def test_the_domain_stack_name_is_the_environments_own(dedicated):
    assert memory_bootstrap.memory_domain_stack_name() != memory_bootstrap.MEMORY_DOMAIN_STACK_NAME


def test_cleanup_discovers_only_the_environments_own_domain(dedicated, monkeypatch):
    from tests.test_teardown_script import teardown

    seen = []
    monkeypatch.setattr(
        teardown.bs, "get_stack_outputs", lambda region, name: seen.append(name) or {},
    )
    target = teardown.memory_domain_target("cn-northwest-1", "e2")
    assert seen == ["launchpad-memory-domain-e2"]
    assert target[:2] == ("cdk-stack", "launchpad-memory-domain-e2")


def test_a_missing_domain_stack_stops_the_bootstrap(dedicated, monkeypatch):
    from tests.test_bootstrap_script import bootstrap_script

    monkeypatch.setattr(bootstrap_script, "ensure_agentcore_cli", lambda: "test")
    monkeypatch.setattr(bootstrap_script, "missing_stacks",
                        lambda _: ["launchpad-memory-domain-e2"])
    monkeypatch.setattr(bootstrap_script, "stack_exists", lambda *a: True)
    monkeypatch.setattr(bootstrap_script, "argparse", SimpleNamespace(
        ArgumentParser=lambda **kw: SimpleNamespace(
            add_argument=lambda *a, **k: None,
            parse_args=lambda: SimpleNamespace(
                region="cn-northwest-1", check_memory_admin=False, skip_cdk=True,
            ),
        ),
    ))
    assert bootstrap_script.main() == 1
