"""The refusal list every deploy/update/delete script shares (scripts/env_guard.py).

Hermetic, standard library + pytest. Run from the backend environment:
    cd backend && uv run pytest ../scripts/tests/test_env_guard.py -q
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

LAUNCHPAD = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(LAUNCHPAD))

from scripts import env_guard  # noqa: E402

# The bash scripts cannot import the Python module, so each carries the lists inline.
BASH_COPIES = (
    "scripts/host-update.sh",
    "scripts/install_policy_host.sh",
    "scripts/rotate-admin-password.sh",
    "infra/ec2/bootstrap-host.sh",
)


@pytest.mark.parametrize("value", ["v3", "n1", "lab", "a", "x07"])
def test_a_named_environment_is_accepted(value):
    assert env_guard.require_env_name(value, source="--env") == value


@pytest.mark.parametrize("value", ["1", "007", "42", "1a", "2ab"])
def test_a_name_that_begins_with_a_digit_is_refused(value):
    """Environments are told apart by the `-<env>` their resources END in, and a name with
    no suffix ends in its region (`…-cn-northwest-1`). An environment called `1` would
    therefore own, by every `*-1` pattern — a host role's IAM statements, the permissions
    boundary, the back-fill — the unsuffixed resources of that region. The first character
    is a letter; no region ends in one after a hyphen."""
    with pytest.raises(env_guard.FrozenEnvironmentError, match="the first a letter"):
        env_guard.require_env_name(value, source="--env")


@pytest.mark.parametrize("value", ["", None, "default"])
def test_the_frozen_environments_are_refused(value):
    with pytest.raises(env_guard.FrozenEnvironmentError, match="frozen environment"):
        env_guard.require_env_name(value, source="--env")


@pytest.mark.parametrize("value", ["kb", "V2", "abcd", "v-2", " v2", "v2 ", "YOUR_ENV"])
def test_an_invalid_or_reserved_name_is_refused(value):
    with pytest.raises(env_guard.FrozenEnvironmentError):
        env_guard.require_env_name(value, source="--env")


def test_the_refusal_names_where_the_value_came_from():
    with pytest.raises(env_guard.FrozenEnvironmentError, match="LAUNCHPAD_ENV_NAME is empty"):
        env_guard.require_env_name("", source="LAUNCHPAD_ENV_NAME")


def test_a_refusal_is_a_value_error():
    assert issubclass(env_guard.FrozenEnvironmentError, ValueError)


@pytest.mark.parametrize("stack", ["launchpad-cn-ec2-v3", "launchpad-cn-console-nlb-v3"])
def test_a_stack_of_the_named_environment_is_accepted(stack):
    assert env_guard.require_stack_name(stack, "v3", source="--stack-name") == stack


@pytest.mark.parametrize("stack", sorted(env_guard.FROZEN_STACK_NAMES))
def test_the_default_environments_stacks_are_refused(stack):
    with pytest.raises(env_guard.FrozenEnvironmentError, match="no named environment owns it"):
        env_guard.require_stack_name(stack, "v3", source="--stack-name")


@pytest.mark.parametrize("stack", ["", None, "launchpad-cn-ec2-n1", "launchpad-cn-ec2v2", "v3"])
def test_a_stack_that_is_not_the_environments_is_refused(stack):
    with pytest.raises(env_guard.FrozenEnvironmentError):
        env_guard.require_stack_name(stack, "v3", source="--stack-name")


@pytest.mark.parametrize("env_name,stack", [
    ("ec2", "launchpad-cn-ec2"), ("nlb", "launchpad-cn-console-nlb"),
])
def test_an_environment_named_like_a_frozen_stacks_ending_cannot_claim_it(env_name, stack):
    """The suffix rule alone would accept these two: the list is what refuses them."""
    assert stack.endswith(f"-{env_name}")
    with pytest.raises(env_guard.FrozenEnvironmentError, match="no named environment owns it"):
        env_guard.require_stack_name(stack, env_name, source="--stack-name")


def _bash_list(text: str, name: str) -> set[str]:
    match = re.search(rf'^{name}="([^"]*)"', text, flags=re.MULTILINE)
    assert match, f"{name} is not declared"
    return set(match.group(1).split())


@pytest.mark.parametrize("relative", BASH_COPIES)
def test_the_bash_copies_carry_the_same_frozen_names(relative):
    text = (LAUNCHPAD / relative).read_text()
    # bash cannot hold the empty name in a word list: every copy tests -z separately.
    assert _bash_list(text, "FROZEN_ENV_NAMES") == env_guard.FROZEN_ENV_NAMES - {""}
    assert _bash_list(text, "RESERVED_ENV_NAMES") == env_guard.RESERVED_ENV_NAMES
    assert "^[a-z][a-z0-9]{0,2}$" in text
    assert re.search(r'-z "\$\{?[A-Za-z_]+', text)


def test_the_nlb_stack_is_named_for_its_environment():
    """The NLB stack is created by `scripts/deploy_cn.py`, which names it
    `launchpad-cn-console-nlb-<env>`."""
    deploy = (LAUNCHPAD / "scripts/deploy_cn.py").read_text()
    assert 'f"launchpad-cn-console-nlb-{cfg[\'environment\']}"' in deploy


@pytest.mark.parametrize("path", ["infra/stacks/naming.py", "backend/app/core/naming.py"])
def test_the_cdk_app_and_the_backend_refuse_the_same_environments(path):
    """Two more copies, in packages that cannot import this module: the CDK app's gate
    and the backend's settings (`Settings.env_name` is validated against it, so a backend
    started under a frozen name does not come up)."""
    naming = (LAUNCHPAD / path).read_text()
    for constant, expected in (("FROZEN_ENV_NAMES", env_guard.FROZEN_ENV_NAMES),
                               ("RESERVED_ENV_NAMES", env_guard.RESERVED_ENV_NAMES)):
        match = re.search(rf"^{constant} = frozenset\(\{{([^}}]*)\}}\)", naming,
                          flags=re.MULTILINE)
        assert match, f"{path} declares no {constant}"
        assert set(re.findall(r'"([^"]*)"', match.group(1))) == expected
    assert ('ENV_NAME_MAX_LEN = 3\n'
            'ENV_NAME_PATTERN = rf"^[a-z][a-z0-9]{{0,{ENV_NAME_MAX_LEN - 1}}}$"') in naming
    assert env_guard.ENV_NAME_PATTERN == "[a-z][a-z0-9]{0,2}"


def test_the_host_template_refuses_the_same_environments():
    template = (LAUNCHPAD / "infra/ec2/launchpad-cn-ec2.yaml").read_text()
    rule = template[template.index("  EnvNameIsNamedAndNotFrozen:"):]
    rule = rule[:rule.index("\n  EnvNameIsNotReserved:")]
    refused = set(re.findall(r'!Not \[!Equals \[!Ref EnvName, "([^"]*)"\]\]', rule))
    # "default" is seven characters: the parameter's pattern already refuses it
    assert refused == env_guard.FROZEN_ENV_NAMES - {"default"}


def test_the_frozen_names_are_the_repositorys_one_list():
    """`platform/guard` at the top of the repository is the one source of the frozen names.

    A Launchpad host checks out this product's subdirectory only, so its scripts cannot
    read that list at run time: `env_guard.py` (and, through the tests above, the bash
    scripts, the CDK app and the host template) keeps a literal copy, and this test fails
    when the copy and the list differ in either direction.
    """
    import importlib.util

    source = LAUNCHPAD.parent / "platform" / "guard" / "frozen_guard.py"
    if not source.is_file():
        pytest.skip("platform/guard is not in this tree (a checkout of launchpad/ alone)")
    spec = importlib.util.spec_from_file_location("frozen_guard", source)
    frozen_guard = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = frozen_guard
    spec.loader.exec_module(frozen_guard)
    frozen = frozen_guard.load(operator=None)   # a host has the repository's list alone

    assert env_guard.FROZEN_ENV_NAMES == frozen.launchpad_env_names
    assert env_guard.FROZEN_STACK_NAMES == frozen.launchpad_stack_names
